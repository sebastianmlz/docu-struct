"""Unit tests for PDF rasterization and image utilities."""

import contextlib
import io
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pypdfium2 as pdfium
import pytest
from PIL import Image

from docustruct.services.pdf_converter import (
    CorruptPDFError,
    ExceededPageLimitError,
    PDFConverterService,
    has_pending_conversions,
)
from docustruct.utils.image_utils import (
    base64_data_uri_to_pil,
    optimize_image_for_vision,
    pil_to_base64_data_uri,
)


def create_synthetic_pdf(num_pages: int = 2) -> bytes:
    """A PDF with blank pages, built in memory."""
    doc = pdfium.PdfDocument.new()
    for _ in range(num_pages):
        # A4 in points.
        doc.new_page(595, 842)
    buffer = io.BytesIO()
    doc.save(buffer)
    doc.close()
    return buffer.getvalue()


def test_pil_to_base64_and_back():
    img = Image.new("RGB", (200, 100), color="blue")
    uri = pil_to_base64_data_uri(img, image_format="JPEG")

    assert uri.startswith("data:image/jpeg;base64,")

    recovered = base64_data_uri_to_pil(uri)
    assert recovered.size == (200, 100)


def test_optimize_image_resizes_large_images():
    large_img = Image.new("RGB", (4000, 2000), color="red")
    optimized = optimize_image_for_vision(large_img, max_dimension=2048)

    assert optimized.width == 2048
    assert optimized.height == 1024


def test_optimize_image_handles_rgba_alpha():
    rgba_img = Image.new("RGBA", (100, 100), color=(255, 0, 0, 128))
    optimized = optimize_image_for_vision(rgba_img)

    assert optimized.mode == "RGB"


@pytest.mark.parametrize("alpha, expected", [(0, 255), (128, 159), (255, 64)])
def test_optimize_image_composites_grayscale_on_white(alpha, expected):
    with Image.new("LA", (1, 1), (64, alpha)) as source:
        with optimize_image_for_vision(source) as optimized:
            assert optimized.getpixel((0, 0)) == (expected, expected, expected)
        assert source.getpixel((0, 0)) == (64, alpha)


@pytest.mark.parametrize("alpha, expected", [(0, 255), (128, 127), (255, 0)])
def test_optimize_image_composites_palette_on_white(alpha, expected):
    with Image.new("P", (1, 1), 0) as source:
        source.putpalette([255, 0, 0])
        source.info["transparency"] = bytes([alpha])
        with optimize_image_for_vision(source) as optimized:
            assert optimized.getpixel((0, 0)) == (255, expected, expected)
        assert source.getpixel((0, 0)) == 0


def test_convert_synthetic_pdf_success():
    pdf_bytes = create_synthetic_pdf(num_pages=3)
    service = PDFConverterService(dpi=150, max_pages=10)

    rendered_doc = service.convert(pdf_bytes)

    assert rendered_doc.total_pages == 3
    assert rendered_doc.dpi == 150
    assert len(rendered_doc.pages) == 3

    # A4 at 150 DPI: 595 * (150/72) = ~1240 px, 842 * (150/72) = ~1754 px
    first_page = rendered_doc.pages[0]
    assert first_page.page_number == 1
    assert 1238 <= first_page.width_px <= 1242
    assert 1752 <= first_page.height_px <= 1756
    assert first_page.image_base64_uri.startswith("data:image/jpeg;base64,")


def test_convert_corrupt_pdf_fails_fast():
    service = PDFConverterService()
    corrupt_bytes = b"This is not a valid PDF"

    with pytest.raises(CorruptPDFError):
        service.convert(corrupt_bytes)


def test_pdfium_error_is_private(monkeypatch, caplog):
    open_pdf = MagicMock(side_effect=RuntimeError("private PDF content"))
    monkeypatch.setattr(pdfium, "PdfDocument", open_pdf)
    with pytest.raises(CorruptPDFError) as exc_info:
        PDFConverterService().convert(b"%PDF-1.4 dummy")

    open_pdf.assert_called_once()
    assert str(exc_info.value) == "The PDF is invalid or damaged."
    assert "private PDF content" not in caplog.text


def test_convert_exceeds_max_pages_fails_fast():
    pdf_bytes = create_synthetic_pdf(num_pages=6)
    service = PDFConverterService(max_pages=5)

    with pytest.raises(ExceededPageLimitError) as exc_info:
        service.convert(pdf_bytes)

    assert "exceeds the limit of 5 pages" in str(exc_info.value)


def test_shutdown_sees_worker_waiting_for_pdfium(monkeypatch):
    """Between owners the lock is free, but the waiting worker still prevents process exit."""
    waiting, proceed = threading.Event(), threading.Event()
    lock = MagicMock()
    lock.locked.return_value = False

    def wait_to_acquire():
        waiting.set()
        assert proceed.wait(5)

    lock.__enter__.side_effect = wait_to_acquire
    monkeypatch.setattr("docustruct.services.pdf_converter._PDFIUM_LOCK", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(PDFConverterService().convert, b"")
        try:
            assert waiting.wait(5)
            assert has_pending_conversions()
        finally:
            proceed.set()
        with pytest.raises(CorruptPDFError):
            worker.result(timeout=5)
    assert not has_pending_conversions()


def test_concurrent_conversions_never_overlap_inside_pdfium(monkeypatch):
    """PDFium is not thread-safe, even with different documents."""
    pdf_bytes = create_synthetic_pdf(num_pages=1)
    real_len, real_close = pdfium.PdfDocument.__len__, pdfium.PdfDocument.close
    open_documents: set[pdfium.PdfDocument] = set()
    open_counts: list[int] = []
    both_inside = threading.Barrier(2)

    def tracked_len(document):
        open_documents.add(document)
        open_counts.append(len(open_documents))
        # Without a lock both threads meet here. With it, the first one waits alone until the barrier breaks.
        with contextlib.suppress(threading.BrokenBarrierError):
            both_inside.wait(timeout=1)
        return real_len(document)

    def tracked_close(document):
        open_documents.discard(document)
        real_close(document)

    monkeypatch.setattr(pdfium.PdfDocument, "__len__", tracked_len)
    monkeypatch.setattr(pdfium.PdfDocument, "close", tracked_close)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(PDFConverterService().convert, [pdf_bytes, pdf_bytes]))

    assert [result.total_pages for result in results] == [1, 1]
    assert open_counts == [1, 1]


def test_convert_preserves_page_colors_in_order():
    shades = [0, 160, 80, 240]
    with io.BytesIO() as buffer, contextlib.ExitStack() as stack:
        pages = [stack.enter_context(Image.new("L", (595, 842), shade)) for shade in shades]
        pages[0].save(buffer, format="PDF", save_all=True, append_images=pages[1:], resolution=72)
        rendered_doc = PDFConverterService(dpi=150, max_pages=4).convert(buffer.getvalue())

    assert rendered_doc.total_pages == 4
    assert [p.page_number for p in rendered_doc.pages] == [1, 2, 3, 4]
    for p, shade in zip(rendered_doc.pages, shades, strict=True):
        assert p.width_px > 1200
        assert p.height_px > 1700
        assert p.image_base64_uri.startswith("data:image/jpeg;base64,")
        with base64_data_uri_to_pil(p.image_base64_uri) as image:
            assert image.getpixel((100, 100)) == pytest.approx((shade, shade, shade), abs=2)
