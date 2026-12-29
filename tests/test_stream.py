"""Live processing events and stream cleanup."""

import asyncio
import json
import threading
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from docustruct.core.cache import document_cache
from docustruct.core.config import settings
from docustruct.core.security import concurrency_guard
from docustruct.main import app
from docustruct.services.pdf_converter import PDFConverterService
from docustruct.services.vision_extractor import ExtractionModelError, VisionExtractorService
from tests.test_api import create_synthetic_pdf
from tests.test_partial_extraction import PROCESS, table_page

STREAM = PROCESS + "/stream"
client = TestClient(app)


def upload():
    return {"file": ("synthetic.pdf", create_synthetic_pdf(2), "application/pdf")}


async def run_request(spec_version, closed, send, path=STREAM):
    request = httpx.Request("POST", "http://testserver" + path, files=upload())
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "method": "POST",
        "path": path,
        "headers": [(key.lower(), value) for key, value in request.headers.raw],
        "query_string": b"",
    }
    body = request.read()

    async def receive():
        nonlocal body
        if body:
            data, body = body, b""
            return {"type": "http.request", "body": data}
        await closed.wait()
        return {"type": "http.disconnect"}

    await app(scope, receive, send)


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
@pytest.mark.parametrize("limit", [0, 1])
async def test_disconnect_holds_slot_until_render_finishes(monkeypatch, spec_version, limit, tmp_path, caplog):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", limit)
    monkeypatch.setattr(settings, "DAILY_QUOTA_DB", tmp_path / "quota.sqlite3")
    closed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def render(*args):
        loop.call_soon_threadsafe(closed.set)
        release.wait(5)
        raise RuntimeError

    monkeypatch.setattr(PDFConverterService, "convert", render)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock())
    send = AsyncMock()
    request = asyncio.create_task(run_request(spec_version, closed, send))
    try:
        async with asyncio.timeout(5):
            await closed.wait()
            await asyncio.wait({request}, timeout=0.1)
            assert concurrency_guard.active_jobs == 1
    finally:
        release.set()
        await request
    assert "Unhandled request error" not in caplog.text
    assert all(call.args[0].get("status", 200) < 500 for call in send.await_args_list)
    assert not settings.DAILY_QUOTA_DB.exists()
    assert concurrency_guard.active_jobs == 0


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
@pytest.mark.parametrize("disconnect", [False, True])
async def test_live_progress_while_second_page_is_pending(monkeypatch, disconnect, spec_version):
    release = asyncio.Event()
    started = asyncio.Event()
    stopped = asyncio.Event()
    closed = asyncio.Event()
    events = []
    monkeypatch.setattr(settings, "PAGE_EXTRACTION_CONCURRENCY", 2)

    async def extract(page_number, **kwargs):
        if page_number == 2:
            started.set()
            try:
                await release.wait()
            finally:
                await asyncio.sleep(0.01)
                stopped.set()
        return table_page(page_number)

    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock(side_effect=extract))

    async def send(message):
        if message.get("body"):
            event = json.loads(message["body"])
            events.append(event)
            if event.get("completed_pages") == 1:
                await started.wait()
                assert not stopped.is_set()
                if disconnect:
                    closed.set()
                else:
                    release.set()

    async with asyncio.timeout(5):
        await run_request(spec_version, closed, send)
    assert events[0] == {"type": "progress", "completed_pages": 0, "total_pages": 2}
    assert events[1] == {"type": "progress", "completed_pages": 1, "total_pages": 2}
    assert stopped.is_set()
    assert concurrency_guard.active_jobs == 0
    if disconnect:
        assert len(events) == 2
    else:
        assert events[2] == {"type": "progress", "completed_pages": 2, "total_pages": 2}
        assert events[3]["result"]["status"] == "success"


def test_partial_stream_and_shared_cache(monkeypatch):
    files = upload()
    extract = AsyncMock(side_effect=[table_page(1), ExtractionModelError("private"), table_page(1), table_page(2)])
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    response = client.post(STREAM, files=files)
    assert response.headers["content-type"] == "application/x-ndjson"
    assert response.headers["X-Cache-Status"] == "MISS"
    assert response.headers.get("Cache-Control") == "no-store"
    events = [json.loads(line) for line in response.iter_lines()]
    assert events[-2]["completed_pages"] == 2
    assert events[-1]["type"] == "result"
    assert events[-1]["result"]["status"] == "partial_success"
    assert events[-1]["result"]["data"]["failed_pages"] == [2]
    assert "private" not in response.text
    complete = client.post(PROCESS, files=files)
    assert complete.headers["X-Cache-Status"] == "MISS"
    cached = client.post(STREAM, files=files)
    assert cached.headers["X-Cache-Status"] == "HIT"
    cached_data = cached.json()["result"]["data"]
    fresh_data = complete.json()["data"]
    assert cached_data.pop("document_id") != fresh_data.pop("document_id")
    assert cached_data == fresh_data
    assert extract.await_count == 4


@pytest.mark.parametrize("path", [PROCESS, STREAM])
def test_cache_hit_uses_current_upload_metadata(monkeypatch, path):
    pdf = create_synthetic_pdf(1)
    extract = AsyncMock(return_value=table_page(1))
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    first = client.post(PROCESS, files={"file": ("private.pdf", pdf)})
    assert first.headers["X-Cache-Status"] == "MISS"
    assert first.headers.get("Cache-Control") == "no-store"
    first_data = first.json()["data"]
    assert first_data["filename"] == "private.pdf"
    assert first_data["document_id"].strip()
    key = document_cache.compute_cache_key(pdf, settings.OPENAI_MODEL, settings.PDF_RENDER_DPI)

    def assert_metadata_cleared():
        entry = document_cache.get(key)
        assert entry is not None
        assert entry.data.filename == ""
        assert entry.data.document_id == ""

    assert_metadata_cleared()
    visitor = TestClient(app, client=("192.0.2.2", 5000))
    cached = visitor.post(path, files={"file": ("new upload.pdf", pdf)})
    assert cached.headers["X-Cache-Status"] == "HIT"
    assert cached.headers.get("Cache-Control") == "no-store"
    result = cached.json()["result"] if path == STREAM else cached.json()
    data = result["data"]
    assert data["filename"] == "new_upload.pdf"
    assert "private.pdf" not in cached.text
    assert data["document_id"].strip() and data["document_id"] != first_data["document_id"]
    assert data["pages"] == first_data["pages"]
    assert_metadata_cleared()
    extract.assert_awaited_once()


@pytest.mark.parametrize(
    "failure,code", [(ExtractionModelError, "extraction_failed"), (RuntimeError, "internal_error")]
)
def test_safe_terminal_error(monkeypatch, caplog, failure, code):
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock(side_effect=failure("private")))
    response = client.post(STREAM, files=upload())
    assert response.status_code == 200
    terminal = json.loads(response.text.splitlines()[-1])
    assert terminal["type"] == "error"
    assert terminal["error"]["code"] == code
    assert terminal["error"]["message"]
    assert "private" not in response.text + caplog.text


def test_stream_timeout(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock())
    response = client.post(STREAM, files=upload())
    assert response.json()["error"]["code"] == "processing_timeout"
    assert concurrency_guard.active_jobs == 0


def test_stream_rejects_invalid_upload_before_start():
    response = client.post(STREAM, files={"file": ("invalid.pdf", b"invalid")})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_pdf_signature"


@pytest.mark.parametrize("path", [PROCESS, STREAM])
async def test_timeout_and_disconnect_while_rendering(monkeypatch, path):
    release = threading.Event()
    closed = asyncio.Event()
    sent = asyncio.Event()
    started = threading.Event()

    def render(*args):
        started.set()
        release.wait(5)
        raise RuntimeError

    async def send(message):
        if message.get("body"):
            event = json.loads(message["body"])
            assert event.get("error", event)["code"] == "processing_timeout"
            sent.set()
            closed.set()

    monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(PDFConverterService, "convert", render)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock())
    request = asyncio.create_task(run_request("2.4", closed, send, path))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        assert started.is_set()
        await asyncio.wait_for(request, 1)
        assert concurrency_guard.active_jobs == 1
    finally:
        release.set()
        await request
    async with asyncio.timeout(2):
        while concurrency_guard.active_jobs:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("path", [PROCESS, STREAM])
async def test_slot_released_before_sending_result(monkeypatch, path):
    extract = AsyncMock(side_effect=[table_page(1), table_page(2)])
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    results = []

    async def send(message):
        if message.get("body"):
            event = json.loads(message["body"])
            if event.get("type") != "progress":
                assert concurrency_guard.active_jobs == 0
                results.append(event.get("result", event)["status"])

    await run_request("2.4", asyncio.Event(), send, path)
    assert results == ["success"]


@pytest.mark.parametrize("path", [PROCESS, STREAM])
@pytest.mark.parametrize("limit,padding,expected", [(2, 1_150_000, 200), (1, 1_150_000, 413), (1, 1_050_000, 413)])
def test_large_upload_stays_in_memory(monkeypatch, path, limit, padding, expected):
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", limit)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock(return_value=table_page(1)))
    pdf = create_synthetic_pdf(1).replace(b"%%EOF", b"%" + b"x" * padding + b"\n%%EOF")
    assert len(pdf) > 1024 * 1024
    with patch("tempfile.SpooledTemporaryFile.rollover") as rollover:
        response = client.post(path, files={"file": ("large.pdf", pdf)})
    rollover.assert_not_called()
    assert response.status_code == expected
    if expected == 413:
        assert response.json()["code"] == "file_too_large"
    else:
        result = json.loads(response.text.splitlines()[-1])
        assert result.get("result", result)["status"] == "success"


async def test_cancelled_page_ends_stream(monkeypatch, caplog):
    monkeypatch.setattr(
        VisionExtractorService, "aextract_page", AsyncMock(side_effect=asyncio.CancelledError("private"))
    )
    events = []

    async def send(message):
        if message.get("body"):
            events.append(json.loads(message["body"]))

    async with asyncio.timeout(2):
        await run_request("2.4", asyncio.Event(), send)
    assert events[-1]["type"] == "error"
    assert events[-1]["error"]["code"] == "internal_error"
    assert "private" not in json.dumps(events) + caplog.text
    assert concurrency_guard.active_jobs == 0
