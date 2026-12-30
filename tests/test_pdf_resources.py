"""Resource lifetimes during PDF processing."""

import weakref
from unittest.mock import MagicMock

import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.datastructures import UploadFile

from docustruct.main import app
from docustruct.schemas.document import PageExtraction
from docustruct.services.pdf_converter import PDFConverterService, RenderedDocument, RenderedPage
from docustruct.services.vision_extractor import VisionExtractorService
from docustruct.utils.image_utils import optimize_image_for_vision, pil_to_base64_data_uri


def test_previous_bitmap_is_released_before_next_render(monkeypatch):
    doc = MagicMock()
    doc.__len__.return_value = 2
    page = doc.get_page.return_value
    page.get_size.return_value = (10, 10)

    class Bitmap:
        def to_pil(self):
            return Image.new("RGB", (10, 10))

        def close(self):
            pass

    bitmaps: list[weakref.ReferenceType[Bitmap]] = []

    def render(scale):
        if bitmaps:
            assert bitmaps[-1]() is None
        bitmap = Bitmap()
        bitmaps.append(weakref.ref(bitmap))
        return bitmap

    page.render.side_effect = render
    monkeypatch.setattr(pdfium, "PdfDocument", lambda data: doc)
    PDFConverterService().convert(b"%PDF-1.4 dummy")
    assert len(bitmaps) == 2
    assert bitmaps[-1]() is None


@pytest.mark.parametrize("paste_failure", [False, True])
def test_palette_cleanup_during_resize_or_paste_failure(monkeypatch, paste_failure):
    original = Image.new("P", (16, 16))
    converted = original.convert("RGBA")
    mask = converted.getchannel("A")
    background = Image.new("RGB", original.size)
    monkeypatch.setattr(original, "convert", lambda mode: converted)
    monkeypatch.setattr(converted, "getchannel", lambda channel: mask)
    monkeypatch.setattr(Image, "new", lambda *args: background)
    if paste_failure:
        monkeypatch.setattr(background, "paste", MagicMock(side_effect=OSError))
        with pytest.raises(OSError):
            optimize_image_for_vision(original, max_dimension=8)
    else:
        resized = optimize_image_for_vision(original, max_dimension=8)
        assert resized.size == (8, 8)
        resized.load()
        resized.close()
    original.load()
    for temporary in (converted, mask, background):
        with pytest.raises(ValueError, match="closed"):
            temporary.load()


@pytest.mark.parametrize("failure", [None, "conversion", "encoding"])
def test_render_closes_resources_in_order(monkeypatch, failure):
    doc = MagicMock()
    doc.__len__.return_value = 1
    page = doc.get_page.return_value
    page.get_size.return_value = (10, 10)
    bitmap = page.render.return_value
    image = bitmap.to_pil.return_value
    image.width = image.height = 10
    closed = []
    for name, resource in [("image", image), ("bitmap", bitmap), ("page", page), ("document", doc)]:
        resource.close.side_effect = lambda name=name: closed.append(name)
    monkeypatch.setattr(pdfium, "PdfDocument", lambda data: doc)
    encode = MagicMock(return_value="uri")
    monkeypatch.setattr("docustruct.services.pdf_converter.pil_to_base64_data_uri", encode)
    if failure:
        operation = bitmap.to_pil if failure == "conversion" else encode
        operation.side_effect = RuntimeError("failed")
        with pytest.raises(RuntimeError, match="failed"):
            PDFConverterService().convert(b"%PDF-1.4 dummy")
    else:
        PDFConverterService().convert(b"%PDF-1.4 dummy")
    expected = ["bitmap", "page", "document"]
    if failure != "conversion":
        expected.insert(0, "image")
    assert closed == expected


def test_encoding_failure_closes_resized_image_only(monkeypatch):
    original = Image.new("RGB", (4096, 16))
    resized = MagicMock()
    resized.save.side_effect = OSError
    monkeypatch.setattr(original, "resize", lambda *args: resized)
    with pytest.raises(OSError):
        pil_to_base64_data_uri(original)
    resized.close.assert_called_once()
    original.load()


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_upload_released_before_extraction(monkeypatch, suffix):
    released = []
    uploads = []
    observed = []

    class TrackedPDF(bytes):
        def __del__(self):
            released.append(True)

    async def read(upload):
        uploads.append(upload)
        return TrackedPDF(b"%PDF-1.4 dummy")

    def convert(self, data):
        assert data == b"%PDF-1.4 dummy"
        page = RenderedPage(page_number=1, width_px=1, height_px=1, image_base64_uri="uri")
        return RenderedDocument(total_pages=1, dpi=72, pages=[page])

    async def extract(self, **kwargs):
        observed.append((bool(released), uploads[0].file.closed))
        return PageExtraction(page_number=1, blocks=[])

    monkeypatch.setattr(UploadFile, "read", read)
    monkeypatch.setattr(PDFConverterService, "convert", convert)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    response = TestClient(app).post(f"/api/v1/documents/process{suffix}", files={"file": ("test.pdf", b"dummy")})
    assert response.status_code == 200
    assert observed == [(True, True)]
