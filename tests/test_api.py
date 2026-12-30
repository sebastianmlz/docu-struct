"""Integration tests for FastAPI endpoints and document processing API."""

import io
import runpy
from unittest.mock import patch
from uuid import UUID

import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from docustruct import main
from docustruct.core.config import settings
from docustruct.core.logging import get_request_id, request_id_ctx
from docustruct.core.security import ServerCapacityExceededError
from docustruct.main import app
from docustruct.schemas.document import (
    BlockType,
    DocumentBlock,
    HeaderMetadataPayload,
    IdentityCredentialPayload,
    PageExtraction,
    TablePayload,
    TableSplitMetadata,
)
from docustruct.services.pdf_converter import CorruptPDFError, EmptyPDFError, PageDimensionExceededError

client = TestClient(app)


def create_synthetic_pdf(num_pages: int = 1) -> bytes:
    doc = pdfium.PdfDocument.new()
    for _ in range(num_pages):
        doc.new_page(595, 842)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def test_health_check_endpoint():
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert "version" in data
    assert "active_model" in data


@pytest.fixture
def observed_request_ids():
    ids = []
    with patch.object(
        main.telemetry_registry, "record_request", side_effect=lambda **kwargs: ids.append(get_request_id())
    ):
        yield ids


@pytest.mark.parametrize("request_id", ["a", "Az09._-" + "x" * 57])
def test_valid_request_id(request_id, observed_request_ids):
    with patch.object(main, "set_request_id", wraps=main.set_request_id) as store_id:
        response = client.get("/api/v1/health", headers={"X-Request-ID": request_id})
    store_id.assert_called_once_with(request_id)
    assert observed_request_ids == [request_id]
    assert response.headers["X-Request-ID"] == request_id


@pytest.mark.parametrize("request_id", [None, "", "x" * 65, "two words", "a/b", "bad\r\nid", "id\n", b"caf\xe9"])
@pytest.mark.asyncio
async def test_missing_or_invalid_request_id(request_id, observed_request_ids):
    headers = {} if request_id is None else {"X-Request-ID": request_id}
    ids = set()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        for _ in range(2):
            with patch.object(main, "set_request_id", wraps=main.set_request_id) as store_id:
                response = await http.get("/api/v1/health", headers=headers)
            generated = response.headers["X-Request-ID"]
            assert UUID(generated).version == 4
            store_id.assert_called_once_with(generated)
            assert observed_request_ids.pop() == generated
            ids.add(generated)
    assert len(ids) == 2


@pytest.mark.parametrize("status", [200, 500])
@pytest.mark.asyncio
async def test_request_id_restores_previous_context(status):
    observed = []

    def record_request(**kwargs):
        observed.append(get_request_id())
        if status == 500:
            raise RuntimeError

    token = request_id_ctx.set("previous")
    try:
        with patch.object(main.telemetry_registry, "record_request", side_effect=record_request):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                response = await http.get("/api/v1/health", headers={"X-Request-ID": "current"})
        assert response.status_code == status
        assert observed == ["current"]
        assert get_request_id() == "previous"
    finally:
        request_id_ctx.reset(token)


def test_web_home_endpoint():
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "DocuStruct" in response.text


def test_process_invalid_file_extension():
    response = client.post(
        "/api/v1/documents/process",
        files={"file": ("documento.txt", b"Plain text", "text/plain")},
    )
    assert response.status_code == 400
    assert response.json() == {"code": "invalid_file_type", "message": "A PDF file (.pdf) is required."}


def test_process_corrupt_pdf_file():
    response = client.post(
        "/api/v1/documents/process",
        files={"file": ("corrupto.pdf", b"Fake PDF without a header", "application/pdf")},
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_pdf_signature",
        "message": "The file lacks the required PDF signature (%PDF-).",
    }


def test_process_exceeds_max_pages_limit():
    pdf_bytes = create_synthetic_pdf(num_pages=6)

    with patch("docustruct.core.config.settings.MAX_PAGES_PER_DOCUMENT", 5):
        response = client.post(
            "/api/v1/documents/process",
            files={"file": ("largo.pdf", pdf_bytes, "application/pdf")},
        )
        assert response.status_code == 400
        assert response.json() == {"code": "page_limit_exceeded", "message": "The PDF exceeds the limit of 5 pages."}


@pytest.mark.asyncio
async def test_process_valid_pdf_end_to_end_mocked():
    pdf_bytes = create_synthetic_pdf(num_pages=2)

    mock_page_1 = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.HEADER_METADATA,
                header_data=HeaderMetadataPayload(document_title="Notarial record"),
            ),
            DocumentBlock(
                reading_order_index=2,
                block_type=BlockType.TABLE,
                table_data=TablePayload(
                    headers=["Nro", "Description"],
                    rows=[["1", "Item A"]],
                    split_metadata=TableSplitMetadata(
                        table_id="tab_1",
                        has_subsequent_continuation=True,
                    ),
                ),
            ),
        ],
    )

    mock_page_2 = PageExtraction(
        page_number=2,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.TABLE,
                table_data=TablePayload(
                    headers=["Nro", "Description"],
                    rows=[["2", "Item B"]],
                    split_metadata=TableSplitMetadata(
                        table_id="tab_1_cont",
                        is_continuation=True,
                        continuation_of_id="tab_1",
                    ),
                ),
            ),
            DocumentBlock(
                reading_order_index=2,
                block_type=BlockType.IDENTITY_CREDENTIAL,
                credential_data=IdentityCredentialPayload(
                    full_name="Sebastián González",
                    id_number="18.999.888-K",
                ),
            ),
        ],
    )

    with patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page") as mock_extract:
        mock_extract.side_effect = [mock_page_1, mock_page_2]

        response = client.post(
            "/api/v1/documents/process",
            files={"file": ("acta_notarial.pdf", pdf_bytes, "application/pdf")},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["metrics"]["total_pages_processed"] == 2
        assert data["metrics"]["duration_seconds"] >= 0.0

        # Check the final result.
        doc_data = data["data"]
        assert doc_data["filename"] == "acta_notarial.pdf"
        assert doc_data["global_metadata"]["document_title"] == "Notarial record"
        assert len(doc_data["extracted_credentials"]) == 1
        assert doc_data["extracted_credentials"][0]["full_name"] == "Sebastián González"

        # Both pages form one table.
        assert len(doc_data["unified_tables"]) == 1
        assert len(doc_data["unified_tables"][0]["rows"]) == 2


def test_process_empty_file_fails():
    response = client.post(
        "/api/v1/documents/process",
        files={"file": ("vacio.pdf", b"", "application/pdf")},
    )
    assert response.status_code == 400
    assert response.json() == {"code": "empty_file", "message": "The uploaded file is empty."}


def test_process_payload_too_large_fails():
    with patch("docustruct.core.config.settings.MAX_UPLOAD_SIZE_MB", 1):
        huge_bytes = b"0" * (2 * 1024 * 1024)  # 2 MB with a 1 MB limit.
        response = client.post(
            "/api/v1/documents/process",
            files={"file": ("pesado.pdf", huge_bytes, "application/pdf")},
        )
        assert response.status_code == 413
        assert response.json() == {"code": "file_too_large", "message": "The file exceeds the size limit of 1 MB."}


def test_process_missing_credentials_returns_503():
    pdf_bytes = create_synthetic_pdf(num_pages=1)
    with (
        patch("docustruct.core.config.settings.OPENAI_API_KEY", SecretStr("")),
        patch("docustruct.core.config.settings.GEMINI_API_KEY", SecretStr("")),
        patch("docustruct.core.config.settings.GOOGLE_API_KEY", SecretStr("")),
    ):
        response = client.post(
            "/api/v1/documents/process",
            files={"file": ("test.pdf", pdf_bytes, "application/pdf")},
        )
        assert response.status_code == 503
        assert response.json() == {"code": "model_not_configured", "message": "The model is not configured."}


def test_framework_errors():
    missing = client.get("/api/v1/missing")
    assert missing.status_code == 404
    assert missing.json() == {"code": "not_found", "message": "Resource not found."}
    method = client.get("/api/v1/documents/process")
    assert method.status_code == 405
    assert method.headers["allow"] == "POST"
    assert method.json() == {"code": "method_not_allowed", "message": "Method not allowed."}
    invalid = client.post("/api/v1/documents/process", data={"file": "private text"})
    assert invalid.status_code == 422
    assert invalid.json() == {"code": "validation_error", "message": "The request is invalid."}


@pytest.mark.parametrize(
    ("origins", "allowed_origin", "credentials"),
    [
        ("*", "*", None),
        ("https://other.example, *", "*", None),
        ("https://other.example, https://app.example", "https://app.example", "true"),
        ("https://other.example", None, None),
    ],
)
def test_cors_origin_headers(origins, allowed_origin, credentials):
    with patch.object(settings, "CORS_ORIGINS", origins):
        cors_client = TestClient(runpy.run_path(main.__file__)["app"])

    headers = {"Origin": "https://app.example"}
    response = cors_client.get("/api/v1/health", headers=headers)
    preflight = cors_client.options("/api/v1/health", headers={**headers, "Access-Control-Request-Method": "GET"})
    assert response.status_code == 200
    assert preflight.status_code == (400 if allowed_origin is None else 200)
    for result in (response, preflight):
        assert result.headers.get("access-control-allow-origin") == allowed_origin
        if allowed_origin is not None:
            assert result.headers.get("access-control-allow-credentials") == credentials


@pytest.mark.parametrize(("method", "status"), [("POST", 200), ("DELETE", 400)])
def test_cors_preflight_methods(method, status):
    with patch.object(settings, "CORS_ORIGINS", "*"):
        cors_app = runpy.run_path(main.__file__)["app"]
    response = TestClient(cors_app).options(
        "/api/v1/documents/process", headers={"Origin": "https://example.com", "Access-Control-Request-Method": method}
    )
    assert response.status_code == status
    assert set(response.headers["access-control-allow-methods"].split(", ")) == {"GET", "POST", "OPTIONS"}
    assert "access-control-allow-credentials" not in response.headers


def test_cors_error_preserves_preflight_headers():
    response = client.options(
        "/api/v1/health", headers={"Origin": "https://example.com", "Access-Control-Request-Method": "UNKNOWN"}
    )
    assert response.status_code == 400
    assert "POST" in response.headers["access-control-allow-methods"]
    assert response.json() == {"code": "cors_denied", "message": "The CORS request was denied."}


def test_preflight_failure_is_private(caplog):
    with patch("docustruct.main.CORSMiddleware.preflight_response", side_effect=RuntimeError("private text")):
        response = TestClient(app, raise_server_exceptions=False).options(
            "/api/v1/health",
            headers={"Origin": "https://example.com", "Access-Control-Request-Method": "GET", "X-Request-ID": "test"},
        )
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "test"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.json() == {"code": "internal_error", "message": "An internal server error occurred."}
    assert "private text" not in caplog.text


@pytest.mark.parametrize("path", ["/metrics", "/api/v1/telemetry"])
def test_disabled_metrics(path):
    with patch("docustruct.core.config.settings.METRICS_ENABLED", False):
        response = client.get(path)
    assert response.status_code == 404
    assert response.json() == {"code": "metrics_disabled", "message": "Metrics are disabled."}


def test_unexpected_error_is_private(caplog):
    with patch(
        "docustruct.services.pdf_converter.PDFConverterService.convert", side_effect=RuntimeError("private text")
    ):
        response = client.post("/api/v1/documents/process", files={"file": ("private.pdf", b"%PDF-1.4 dummy")})
    assert response.status_code == 500
    assert response.json() == {"code": "internal_error", "message": "An internal server error occurred."}
    assert response.headers["X-Request-ID"]
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "private text" not in caplog.text


@pytest.mark.parametrize(
    ("exception", "code", "message"),
    [
        (CorruptPDFError, "corrupt_pdf", "The PDF is invalid or damaged."),
        (EmptyPDFError, "empty_pdf", "The PDF has no pages."),
        (PageDimensionExceededError, "page_too_large", "A page exceeds the maximum dimensions."),
    ],
)
def test_pdf_errors_are_private(exception, code, message, caplog):
    with patch("docustruct.services.pdf_converter.PDFConverterService.convert", side_effect=exception("private text")):
        response = client.post("/api/v1/documents/process", files={"file": ("private.pdf", b"%PDF-1.4 dummy")})
    assert response.status_code == 400
    assert response.json() == {"code": code, "message": message}
    assert "private text" not in caplog.text


def test_busy_server_returns_retry_after():
    with patch("docustruct.core.security.concurrency_guard.acquire_slot", side_effect=ServerCapacityExceededError):
        response = client.post("/api/v1/documents/process", files={"file": ("private.pdf", b"%PDF-1.4 dummy")})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json() == {"code": "server_busy", "message": "All processing slots are in use. Try again later."}


def test_upload_read_error_is_private(caplog):
    with patch("starlette.datastructures.UploadFile.read", side_effect=OSError("private text")):
        response = client.post("/api/v1/documents/process", files={"file": ("private.pdf", b"%PDF-1.4 dummy")})
    assert response.status_code == 400
    assert response.json() == {"code": "upload_read_failed", "message": "Could not read the uploaded file."}
    assert "private text" not in caplog.text


@pytest.mark.parametrize("route", ["process", "process/stream"])
def test_multipart_without_boundary(route, caplog):
    response = client.post(
        f"/api/v1/documents/{route}", headers={"Content-Type": "multipart/form-data"}, content=b"private text"
    )
    assert response.status_code == 400
    assert response.json() == {"code": "invalid_multipart", "message": "The multipart upload is invalid."}
    assert "private text" not in caplog.text


def test_middleware_error_is_private(caplog):
    with patch("docustruct.main.telemetry_registry.record_request", side_effect=RuntimeError("private text")):
        response = TestClient(app, raise_server_exceptions=False).get(
            "/api/v1/health", headers={"X-Request-ID": "test"}
        )
    assert response.status_code == 500
    assert response.json() == {"code": "internal_error", "message": "An internal server error occurred."}
    assert response.headers["X-Request-ID"] == "test"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "private text" not in caplog.text
