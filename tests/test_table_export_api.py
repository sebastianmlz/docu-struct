from io import BytesIO
from threading import get_ident
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from docustruct.api.v1 import documents, tables
from docustruct.core import quota
from docustruct.core.config import settings
from docustruct.main import app
from docustruct.schemas.api_response import ApiError

client = TestClient(app)
URL = "/api/v1/tables/export"
TABLE = {
    "headers": ["Name", "Value"],
    "rows": [["Example", "=1+1"]],
    "split_metadata": {"table_id": "private"},
    "source_pages": [1],
    "joins": [],
}


@pytest.mark.parametrize(
    ("extension", "mime"),
    [("csv", "text/csv; charset=utf-8"), ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")],
)
def test_download_unified_table(extension, mime):
    response = client.post(f"{URL}/{extension}", json=TABLE)
    assert response.status_code == 200
    assert response.headers["content-type"] == mime
    assert response.headers["content-disposition"] == f'attachment; filename="table.{extension}"'
    assert response.headers["cache-control"] == "no-store"
    if extension == "csv":
        assert response.content.decode("utf-8-sig") == "Name,Value\r\nExample,'=1+1\r\n"
    else:
        with ZipFile(BytesIO(response.content)) as archive:
            assert b"=1+1" in archive.read("xl/sharedStrings.xml")
            assert b"<f>" not in archive.read("xl/worksheets/sheet1.xml")


async def test_export_limit_is_shared_by_formats_and_separate_per_ip(monkeypatch):
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", "X-Real-IP")
    monkeypatch.setattr(settings, "RATE_LIMIT_EXPORT_PER_MINUTE", 1)
    headers = {"X-Real-IP": "192.0.2.1"}

    async def chunks():
        pytest.fail("Read a rate-limited body")
        yield b"x"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as session:
        assert (await session.post(f"{URL}/csv", headers=headers, json=TABLE)).status_code == 200
        response = await session.post(f"{URL}/xlsx", headers=headers, content=chunks())
        assert response.status_code == 429
        assert ApiError.model_validate(response.json()).code == "rate_limit_exceeded"
        assert 1 <= int(response.headers["Retry-After"]) <= 60
        assert documents.rate_limiter.is_allowed("192.0.2.1", 1) == (True, 0)
        other = await session.post(f"{URL}/xlsx", headers={"X-Real-IP": "192.0.2.2"}, json=TABLE)
        assert other.status_code == 200


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_export_needs_no_model_or_document_quota(monkeypatch, extension):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 1)
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setattr(settings, key, SecretStr(""))
    reserve = Mock(return_value=60)
    extract = AsyncMock()
    monkeypatch.setattr(quota, "reserve_document", reserve)
    monkeypatch.setattr(documents, "reserve_document", reserve)
    monkeypatch.setattr(documents.VisionExtractorService, "aextract_page", extract)

    response = client.post(f"{URL}/{extension}", json=TABLE)

    assert response.status_code == 200
    reserve.assert_not_called()
    extract.assert_not_called()


@pytest.mark.parametrize(
    ("extension", "payload", "code"),
    [
        ("pdf", TABLE, "validation_error"),
        ("csv", {**TABLE, "rows": ["private"]}, "validation_error"),
        ("xlsx", {**TABLE, "rows": [["private" * 5000]]}, "excel_limit_exceeded"),
    ],
)
def test_export_errors_hide_content(extension, payload, code):
    response = client.post(f"{URL}/{extension}", json=payload)
    assert response.status_code == 422
    assert ApiError.model_validate(response.json()).code == code
    assert "private" not in response.text


def test_export_limits_streamed_body_without_content_length():
    response = client.post(f"{URL}/csv", content=iter([b" " * 1024 * 1024, b"x"]))
    assert response.status_code == 413
    assert ApiError.model_validate(response.json()).code == "table_too_large"


@pytest.mark.parametrize("length", [str(tables.MAX_TABLE_BYTES + 1), "9" * 5000], ids=["over-limit", "long"])
async def test_export_rejects_large_content_length_before_reading(length):
    async def chunks():
        pytest.fail("Read a body declared too large")
        yield b"x"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as session:
        response = await session.post(f"{URL}/csv", headers={"Content-Length": length}, content=chunks())
    assert response.status_code == 413
    assert ApiError.model_validate(response.json()).code == "table_too_large"


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "1"}, {"Content-Length": "invalid"}])
async def test_export_stops_reading_when_body_exceeds_limit(headers):
    async def chunks():
        yield b" " * 1024 * 1024
        yield b"x"
        pytest.fail("Read past the first oversized chunk")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as session:
        response = await session.post(f"{URL}/csv", headers=headers, content=chunks())
    assert response.status_code == 413
    assert ApiError.model_validate(response.json()).code == "table_too_large"


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
async def test_export_runs_validation_and_serialization_off_event_loop(monkeypatch, extension):
    loop_thread = get_ident()
    threads = {}
    validate = tables.TablePayload.model_validate_json
    serialize = getattr(tables, f"export_{extension}")

    def record_validation(body):
        threads["validation"] = get_ident()
        return validate(body)

    def record_serialization(table):
        threads["serialization"] = get_ident()
        return serialize(table)

    monkeypatch.setattr(tables.TablePayload, "model_validate_json", record_validation)
    monkeypatch.setattr(tables, f"export_{extension}", record_serialization)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as session:
        response = await session.post(f"{URL}/{extension}", json=TABLE)
    assert response.status_code == 200
    assert threads["validation"] != loop_thread
    assert threads["serialization"] != loop_thread
