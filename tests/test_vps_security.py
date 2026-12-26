"""Comprehensive standalone security and hardening tests for local and VPS environments."""

import io
from unittest.mock import patch

import pypdfium2 as pdfium
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from docustruct.core.config import Settings, settings
from docustruct.core.security import (
    InMemoryRateLimiter,
    InvalidPDFMagicBytesError,
    ServerCapacityExceededError,
    get_client_ip,
    rate_limiter,
    sanitize_filename,
    validate_pdf_magic_bytes,
)
from docustruct.main import app
from docustruct.schemas.document import PageExtraction
from docustruct.services.pdf_converter import PageDimensionExceededError, PDFConverterService

client = TestClient(app)


def create_minimal_valid_pdf_bytes() -> bytes:
    doc = pdfium.PdfDocument.new()
    doc.new_page(595, 842)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def test_magic_bytes_valid_pdf():
    valid_bytes = create_minimal_valid_pdf_bytes()
    assert valid_bytes.startswith(b"%PDF-")
    # Does not raise.
    validate_pdf_magic_bytes(valid_bytes)


def test_magic_bytes_rejects_html_and_text():
    fake_html = b"<!DOCTYPE html><html><head><title>Phishing</title></head></html>"
    with pytest.raises(InvalidPDFMagicBytesError) as exc_info:
        validate_pdf_magic_bytes(fake_html)
    assert "lacks the required PDF signature" in str(exc_info.value)

    fake_text = b"Nombre,Sueldo,Cargo\nJuan,1000,Analista"
    with pytest.raises(InvalidPDFMagicBytesError):
        validate_pdf_magic_bytes(fake_text)


def test_magic_bytes_rejects_executables():
    fake_pe = b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 50
    with pytest.raises(InvalidPDFMagicBytesError):
        validate_pdf_magic_bytes(fake_pe)


def test_process_endpoint_rejects_fake_pdf_magic_bytes():
    fake_payload = b"<html><script>alert(1)</script></html>"
    response = client.post(
        "/api/v1/documents/process",
        files={"file": ("malware.pdf", fake_payload, "application/pdf")},
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_pdf_signature",
        "message": "The file lacks the required PDF signature (%PDF-).",
    }


@pytest.fixture(scope="module")
def upload_pdf() -> bytes:
    return create_minimal_valid_pdf_bytes()


def test_process_long_filename_preserves_pdf_extension(upload_pdf):
    name = "a" * 150 + ".PDF"
    with patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page") as extract:
        extract.return_value = PageExtraction(page_number=1, blocks=[])
        response = client.post("/api/v1/documents/process", files={"file": (name, upload_pdf, "application/pdf")})

    assert response.status_code == 200
    assert response.json()["data"]["filename"] == "a" * 116 + ".PDF"
    extract.assert_awaited_once()


def test_process_long_filename_rejects_pdf_at_cutoff(upload_pdf):
    name = "a" * 116 + ".pdf.txt"
    with patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page") as extract:
        extract.return_value = PageExtraction(page_number=1, blocks=[])
        response = client.post("/api/v1/documents/process", files={"file": (name, upload_pdf, "application/pdf")})

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_file_type", "message": "A PDF file (.pdf) is required."}
    extract.assert_not_called()


def test_sanitize_filename_path_traversal():
    assert sanitize_filename("../../../../etc/shadow.pdf") == "shadow.pdf"
    assert sanitize_filename("..\\..\\Windows\\System32\\cmd.exe.pdf") == "cmd.exe.pdf"
    assert sanitize_filename("/var/log/nginx/access.pdf") == "access.pdf"


def test_sanitize_filename_control_characters():
    malicious = "factura\x00\x08_confidencial\r\n.pdf"
    clean = sanitize_filename(malicious)
    assert "\x00" not in clean
    assert "\r" not in clean
    assert clean.endswith(".pdf")


def test_sanitize_filename_missing_extension():
    """Also an empty name and no name."""
    assert sanitize_filename("reporte_sin_extension") == "reporte_sin_extension"
    assert sanitize_filename("") == "document.pdf"
    assert sanitize_filename(None) == "document.pdf"


@pytest.mark.parametrize("stem_length", [115, 116, 117, 250])
@pytest.mark.parametrize("extension", [".pdf", ".PDF", ".PdF"])
def test_sanitize_filename_preserves_pdf_extension(stem_length, extension):
    stem = "a" * stem_length
    assert sanitize_filename(stem + extension) == stem[:116] + extension


def test_sanitize_filename_preserves_final_extension_at_cutoff():
    stem = "a" * 116 + ".pdf"
    assert sanitize_filename(stem + ".txt") == "a" * 116 + ".txt"
    assert sanitize_filename(stem + "x") == "a" * 115 + ".pdfx"
    assert sanitize_filename("a" * 150) == "a" * 120


def test_sanitize_filename_oversized_extension_does_not_expose_pdf():
    clean = sanitize_filename("a" * 116 + ".pdf." + "x" * 150)
    assert 0 < len(clean) <= 120
    assert not clean.lower().endswith(".pdf")


@pytest.mark.parametrize("max_keys", [0, -1])
def test_rate_limiter_requires_positive_max_keys(max_keys):
    with pytest.raises(ValueError, match="max_keys"):
        InMemoryRateLimiter(max_keys=max_keys)


def test_rate_limiter_defaults_to_10000_keys():
    limiter = InMemoryRateLimiter()
    for key in range(10_000):
        assert limiter.is_allowed(str(key), max_requests=1) == (True, 0)
    assert len(limiter._requests) == 10_000

    assert limiter.is_allowed("new", max_requests=1) == (True, 0)
    assert len(limiter._requests) == 10_000
    assert "0" not in limiter._requests
    assert "new" in limiter._requests


def test_rate_limiter_evicts_oldest_key_only_for_new_keys():
    limiter = InMemoryRateLimiter(max_keys=2)
    for key in ("first", "second", "first"):
        assert limiter.is_allowed(key, max_requests=2) == (True, 0)
    assert not limiter.is_allowed("first", max_requests=2)[0]
    assert list(limiter._requests) == ["first", "second"]

    assert limiter.is_allowed("third", max_requests=2) == (True, 0)
    assert list(limiter._requests) == ["second", "third"]
    assert limiter.is_allowed("first", max_requests=2) == (True, 0)
    assert list(limiter._requests) == ["third", "first"]


def test_in_memory_rate_limiter_logic():
    limiter = InMemoryRateLimiter()
    test_ip = "192.0.2.45"

    for _ in range(3):
        allowed, retry_after = limiter.is_allowed(test_ip, max_requests=3, window_seconds=10)
        assert allowed is True
        assert retry_after == 0

    allowed, retry_after = limiter.is_allowed(test_ip, max_requests=3, window_seconds=10)
    assert allowed is False
    assert retry_after > 0


@pytest.mark.parametrize("path", ["/api/v1/documents/process", "/api/v1/documents/process/stream"])
def test_process_endpoint_rate_limiting_enforced(monkeypatch, path):
    """Going over the limit returns 429 with Retry-After, counted by the configured client IP header."""
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", "X-Forwarded-For")
    test_ip = "198.51.100.99"
    headers = {"X-Forwarded-For": test_ip}
    fake_pdf = b"%PDF-1.4 dummy valid header content"

    limit = settings.RATE_LIMIT_PROCESS_PER_MINUTE
    # Use up the quota of this IP.
    for _ in range(limit):
        rate_limiter.is_allowed(test_ip, max_requests=limit, window_seconds=60)

    # The next request from that IP is rejected.
    with patch.object(Request, "stream", side_effect=AssertionError("Read a rejected upload")) as stream:
        response = client.post(path, files={"file": ("doc.pdf", fake_pdf, "application/pdf")}, headers=headers)
    stream.assert_not_called()
    assert response.status_code == 429
    assert response.json() == {"code": "rate_limit_exceeded", "message": "The processing rate limit was exceeded."}
    assert int(response.headers["Retry-After"]) > 0


@pytest.mark.parametrize("path", ["/api/v1/documents/process", "/api/v1/documents/process/stream"])
def test_changing_forwarded_header_does_not_avoid_rate_limit(monkeypatch, path):
    """By default the header is ignored, so a new value on each request still counts for the same client."""
    assert Settings.model_fields["CLIENT_IP_HEADER"].default is None
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", None)
    statuses = [
        client.post(
            path,
            files={"file": ("doc.pdf", b"invalid signature", "application/pdf")},
            headers={"X-Forwarded-For": f"198.51.100.{i}"},
        ).status_code
        for i in range(settings.RATE_LIMIT_PROCESS_PER_MINUTE + 1)
    ]

    assert statuses == [400] * settings.RATE_LIMIT_PROCESS_PER_MINUTE + [429]


def _request_with_headers(*headers: tuple[str, str]) -> Request:
    raw_headers = [(name.lower().encode(), value.encode()) for name, value in headers]
    return Request({"type": "http", "headers": raw_headers, "client": ("203.0.113.7", 1234)})


@pytest.mark.parametrize(
    ("configured", "headers", "expected"),
    [
        (None, [("X-Forwarded-For", "198.51.100.1")], "203.0.113.7"),
        (None, [("X-Real-IP", "198.51.100.1")], "203.0.113.7"),
        ("X-Real-IP", [("X-Real-IP", "198.51.100.1")], "198.51.100.1"),
        ("CF-Connecting-IP", [("X-Forwarded-For", "198.51.100.1")], "203.0.113.7"),
        ("X-Forwarded-For", [("X-Forwarded-For", "10.0.0.1, 198.51.100.1")], "198.51.100.1"),
        ("X-Forwarded-For", [("X-Forwarded-For", "10.0.0.1"), ("X-Forwarded-For", "198.51.100.1")], "198.51.100.1"),
        ("X-Forwarded-For", [], "203.0.113.7"),
        ("X-Forwarded-For", [("X-Forwarded-For", "")], "203.0.113.7"),
        ("X-Forwarded-For", [("X-Forwarded-For", "10.0.0.1, ")], "203.0.113.7"),
    ],
)
def test_get_client_ip(monkeypatch, configured, headers, expected):
    """Only the configured header counts, and only its last value, which the nearest proxy added."""
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", configured)

    assert get_client_ip(_request_with_headers(*headers)) == expected


@pytest.mark.asyncio
async def test_concurrency_guard_saturation():
    from docustruct.core.security import ConcurrencyGuard

    strict_guard = ConcurrencyGuard(max_slots=1)

    async with strict_guard.acquire_slot():
        assert strict_guard.active_jobs == 1
        with pytest.raises(ServerCapacityExceededError) as exc_info:
            async with strict_guard.acquire_slot():
                pass
        assert "All processing slots are in use" in str(exc_info.value)

    assert strict_guard.active_jobs == 0
    async with strict_guard.acquire_slot():
        assert strict_guard.active_jobs == 1


def test_pixel_bomb_dimension_rejection():
    doc = pdfium.PdfDocument.new()
    doc.new_page(8000, 8000)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    giant_pdf_bytes = buf.getvalue()

    service = PDFConverterService()
    with pytest.raises(PageDimensionExceededError) as exc_info:
        service.convert(giant_pdf_bytes)

    assert "exceeds the maximum dimensions" in str(exc_info.value)


def test_advanced_security_headers_and_csp():
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    headers = response.headers

    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("X-Frame-Options") == "DENY"
    assert headers.get("X-Permitted-Cross-Domain-Policies") == "none"
    assert headers.get("Cross-Origin-Opener-Policy") == "same-origin"
    assert headers.get("Cross-Origin-Resource-Policy") == "same-origin"

    csp = headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "cdn.tailwindcss.com" in csp
