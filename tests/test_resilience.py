"""Unit tests for resilience, jitter retries, idempotent caching in /process, and job cancellation."""

import asyncio
import logging
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from langchain_core.exceptions import ModelRateLimitError

from docustruct.core.cache import document_cache
from docustruct.core.security import ConcurrencyGuard
from docustruct.core.telemetry import telemetry_registry
from docustruct.main import app
from docustruct.schemas.document import PageExtraction
from docustruct.services.pdf_converter import RenderedDocument, RenderedPage
from docustruct.services.vision_extractor import VisionExtractorService

client = TestClient(app)


@pytest.mark.asyncio
async def test_concurrency_guard_releases_slot_on_cancellation():
    guard = ConcurrencyGuard(max_slots=1)

    with pytest.raises(asyncio.CancelledError):
        async with guard.acquire_slot():
            assert guard.active_jobs == 1
            raise asyncio.CancelledError

    assert guard.active_jobs == 0
    async with guard.acquire_slot():
        assert guard.active_jobs == 1
    assert guard.active_jobs == 0


def api_log_messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == "docustruct.api.documents"]


def test_idempotent_cache_hit_on_process_endpoint(caplog):
    """A repeated upload is served from the cache."""
    caplog.set_level(logging.INFO, logger="docustruct")
    document_cache.clear()
    dummy_pdf_content = b"%PDF-1.4 \n%idempotent-test-content-stream\n%%EOF"

    mock_page_extraction = PageExtraction(page_number=1, blocks=[])
    mock_rendered_doc = RenderedDocument(
        total_pages=1,
        dpi=150,
        pages=[
            RenderedPage(page_number=1, image_base64_uri="data:image/jpeg;base64,mock", width_px=800, height_px=600)
        ],
    )

    with (
        patch("docustruct.services.pdf_converter.PDFConverterService.convert", return_value=mock_rendered_doc),
        patch(
            "docustruct.services.vision_extractor.VisionExtractorService.aextract_page", new_callable=AsyncMock
        ) as mock_extract,
    ):
        mock_extract.return_value = mock_page_extraction

        # First request: a miss, which calls the model.
        files = {"file": ("reporte_idempotente.pdf", dummy_pdf_content, "application/pdf")}
        resp1 = client.post("/api/v1/documents/process", files=files)

        assert resp1.status_code == 200
        assert resp1.headers.get("x-cache-status") == "MISS"
        assert mock_extract.call_count == 1

        # Second request: a hit, with no new model call.
        resp2 = client.post("/api/v1/documents/process", files=files)

        assert resp2.status_code == 200
        assert resp2.headers.get("x-cache-status") == "HIT"
        assert mock_extract.call_count == 1
        assert "served from the cache" in resp2.json()["message"]
        # The file name can hold personal data.
        messages = api_log_messages(caplog)
        # The logs at the start and the end of the processing are among the messages checked below.
        assert any("Processing request" in message for message in messages)
        assert any("Document processed" in message for message in messages)
        assert any("Served from the cache" in message for message in messages)
        assert not [message for message in messages if "reporte_idempotente" in message]


@pytest.mark.asyncio
async def test_vision_extractor_full_jitter_retry_on_429():
    """After a 429 the service waits, tries again and counts the retry."""
    initial_retries = telemetry_registry.to_json()["model_retries"]

    service = VisionExtractorService()
    mock_extraction = PageExtraction(page_number=1, blocks=[])

    mock_chain = MagicMock()
    mock_chain.ainvoke = AsyncMock(
        side_effect=[
            ModelRateLimitError("Rate limit exceeded"),
            mock_extraction,
        ]
    )

    with (
        patch.object(service, "build_lcel_chain", return_value=mock_chain),
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        result = await service.aextract_page(
            image_base64_uri="data:image/jpeg;base64,mock",
            page_number=1,
            total_pages=1,
            max_attempts=3,
        )

        assert result.page_number == 1
        assert mock_chain.ainvoke.call_count == 2
        assert mock_sleep.call_count == 1
        assert telemetry_registry.to_json()["model_retries"] == initial_retries + 1


ONE_PAGE_DOCUMENT = RenderedDocument(
    total_pages=1,
    dpi=150,
    pages=[RenderedPage(page_number=1, image_base64_uri="data:image/jpeg;base64,mock", width_px=800, height_px=600)],
)
PDF_UPLOAD = {"file": ("synthetic.pdf", b"%PDF-1.4 synthetic", "application/pdf")}


async def test_health_answers_while_a_pdf_is_converted():
    started, release = threading.Event(), threading.Event()
    released_in_time = []

    def blocked_convert(self, pdf_bytes):
        started.set()
        # The limit makes the test fail, and not hang, if the conversion blocks the event loop.
        released_in_time.append(release.wait(timeout=5))
        return ONE_PAGE_DOCUMENT

    with (
        patch("docustruct.services.pdf_converter.PDFConverterService.convert", blocked_convert),
        patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page") as mock_extract,
    ):
        mock_extract.return_value = PageExtraction(page_number=1, blocks=[])
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as async_client:
            upload = asyncio.create_task(async_client.post("/api/v1/documents/process", files=PDF_UPLOAD))
            assert await asyncio.to_thread(started.wait, 5)
            health = await async_client.get("/api/v1/health")
            release.set()
            response = await upload

    # False means the health check had to wait until the conversion gave up.
    assert released_in_time == [True]
    assert health.status_code == 200
    assert response.status_code == 200


def test_document_over_the_time_limit_returns_504(caplog):
    async def slow_model(*args, **kwargs):
        await asyncio.sleep(5)

    with (
        patch("docustruct.core.config.settings.DOCUMENT_TIMEOUT_SECONDS", 0.1),
        patch("docustruct.services.pdf_converter.PDFConverterService.convert", return_value=ONE_PAGE_DOCUMENT),
        patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page", slow_model),
    ):
        response = client.post("/api/v1/documents/process", files=PDF_UPLOAD)

    assert response.status_code == 504
    assert response.json() == {
        "code": "processing_timeout",
        "message": "Processing exceeded the time limit of 0.1 seconds.",
    }
    messages = api_log_messages(caplog)
    assert any("Time limit exceeded" in message for message in messages)
    assert not [message for message in messages if "synthetic.pdf" in message]
