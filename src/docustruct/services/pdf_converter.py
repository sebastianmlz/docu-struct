"""PDF to Image rasterization service utilizing pypdfium2."""

import logging
import threading
from contextlib import closing

import pypdfium2 as pdfium
from pydantic import BaseModel, Field

from docustruct.core.config import settings
from docustruct.core.telemetry import telemetry_registry
from docustruct.utils.image_utils import pil_to_base64_data_uri

logger = logging.getLogger("docustruct.pdf_converter")

# PDFium is not thread-safe, not even with different documents: only one thread may use it at a time.
_PDFIUM_LOCK = threading.Lock()
_conversion_count_lock = threading.Lock()
_conversion_count = 0


def has_pending_conversions() -> bool:
    """Count workers waiting to enter PDFium as well as the one rendering."""
    with _conversion_count_lock:
        return _conversion_count > 0


class PDFProcessingError(Exception):
    """Base error of PDF processing."""


class CorruptPDFError(PDFProcessingError):
    """The file is not a PDF or it is damaged."""


class ExceededPageLimitError(PDFProcessingError):
    """The document has more pages than the limit."""


class EmptyPDFError(PDFProcessingError):
    """The document has no pages."""


class PageDimensionExceededError(PDFProcessingError):
    """A page is larger than the limit."""


class RenderedPage(BaseModel):
    page_number: int = Field(ge=1, description="Page number, starting at 1.")
    width_px: int = Field(ge=1, description="Rendered width in pixels, before any reduction for the model.")
    height_px: int = Field(ge=1, description="Rendered height in pixels, before any reduction for the model.")
    image_base64_uri: str = Field(
        description="The page as a JPEG in a base64 data URI, as sent to the model.",
    )


class RenderedDocument(BaseModel):
    total_pages: int = Field(ge=1, description="Number of rendered pages.")
    dpi: int = Field(ge=72, description="DPI the pages were rendered at.")
    pages: list[RenderedPage] = Field(default_factory=list, description="The rendered pages, in order.")


class PDFConverterService:
    def __init__(
        self,
        dpi: int | None = None,
        max_pages: int | None = None,
    ) -> None:
        self.dpi = dpi or settings.PDF_RENDER_DPI
        self.max_pages = max_pages or settings.MAX_PAGES_PER_DOCUMENT
        # PDF sizes are in points, 72 per inch.
        self.render_scale = self.dpi / 72.0

    def convert(self, pdf_bytes: bytes) -> RenderedDocument:
        """Renders the pages of a PDF to images in memory. It blocks, so async code must call it in a thread."""
        global _conversion_count
        with _conversion_count_lock:
            _conversion_count += 1
        try:
            with _PDFIUM_LOCK:
                return self._convert(pdf_bytes)
        finally:
            with _conversion_count_lock:
                _conversion_count -= 1

    def _convert(self, pdf_bytes: bytes) -> RenderedDocument:
        """Checks the integrity and length of the document first, then renders it. Needs _PDFIUM_LOCK."""
        if not pdf_bytes or len(pdf_bytes) < 10:
            raise CorruptPDFError("The file is empty or too short.")

        pdf_doc = None
        try:
            pdf_doc = pdfium.PdfDocument(pdf_bytes)
        except Exception as exc:
            logger.error("Could not open the PDF.")
            raise CorruptPDFError("The PDF is invalid or damaged.") from exc

        try:
            total_pages = len(pdf_doc)
            logger.info("PDF opened. Pages: %d", total_pages)

            if total_pages == 0:
                raise EmptyPDFError("The PDF has no pages.")

            if total_pages > self.max_pages:
                raise ExceededPageLimitError(f"The PDF exceeds the limit of {self.max_pages} pages.")

            rendered_pages: list[RenderedPage] = []

            for page_index in range(total_pages):
                page = None
                try:
                    page = pdf_doc.get_page(page_index)
                    w_pts, h_pts = page.get_size()
                    if w_pts > settings.MAX_PAGE_DIMENSION_POINTS or h_pts > settings.MAX_PAGE_DIMENSION_POINTS:
                        raise PageDimensionExceededError(
                            f"Page {page_index + 1} exceeds the maximum dimensions "
                            f"({w_pts:.0f}x{h_pts:.0f} > {settings.MAX_PAGE_DIMENSION_POINTS} pts)."
                        )

                    with (
                        closing(page.render(scale=self.render_scale)) as bitmap,
                        closing(bitmap.to_pil()) as rendered_image,
                    ):
                        telemetry_registry.record_page_rasterized()
                        width, height = rendered_image.width, rendered_image.height
                        base64_uri = pil_to_base64_data_uri(rendered_image)
                    # The closed bitmap still owns its pixel buffer.
                    del rendered_image, bitmap

                    rendered_pages.append(
                        RenderedPage(
                            page_number=page_index + 1,
                            width_px=width,
                            height_px=height,
                            image_base64_uri=base64_uri,
                        )
                    )
                    logger.debug(
                        "Page %d/%d rendered (%dx%d px)",
                        page_index + 1,
                        total_pages,
                        width,
                        height,
                    )
                finally:
                    if page is not None:
                        page.close()

            return RenderedDocument(
                total_pages=total_pages,
                dpi=self.dpi,
                pages=rendered_pages,
            )

        finally:
            if pdf_doc is not None:
                pdf_doc.close()
