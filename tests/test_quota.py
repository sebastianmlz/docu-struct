"""Daily document limits across clients, routes and workers."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime
from multiprocessing import get_context
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from docustruct.core.cache import document_cache
from docustruct.core.config import Settings, settings
from docustruct.core.quota import reserve_document
from docustruct.main import app
from docustruct.services.vision_extractor import VisionExtractorService
from tests.test_api import create_synthetic_pdf
from tests.test_partial_extraction import PROCESS, table_page


@pytest.fixture
def quota(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 1)
    monkeypatch.setattr(settings, "DAILY_QUOTA_DB", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(document_cache, "enabled", False)
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", "X-Forwarded-For")
    extract = AsyncMock(return_value=table_page(1))
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    return extract


@pytest.mark.parametrize("first,second", [(PROCESS, PROCESS + "/stream"), (PROCESS + "/stream", PROCESS)])
def test_shared_daily_limit(quota, first, second):
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    headers = {"X-Forwarded-For": "192.0.2.1"}
    assert TestClient(app).post(first, files=files, headers=headers).status_code == 200
    headers["X-Forwarded-For"] = "192.0.2.2, 192.0.2.1"
    blocked = TestClient(app).post(second, files=files, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 86400
    quota.assert_awaited_once()
    headers["X-Forwarded-For"] = "192.0.2.2"
    assert TestClient(app).post(second, files=files, headers=headers).status_code == 200
    assert quota.await_count == 2
    assert b"192.0.2." not in settings.DAILY_QUOTA_DB.read_bytes()


def test_equivalent_ipv6_addresses_share_quota(quota):
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    headers = {"X-Forwarded-For": "2001:db8::1"}
    assert client.post(PROCESS, files=files, headers=headers).status_code == 200
    headers["X-Forwarded-For"] = "2001:0DB8:0:0:0:0:0:1"
    blocked = client.post(PROCESS + "/stream", files=files, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    quota.assert_awaited_once()


def test_configured_daily_limit(quota, monkeypatch):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 2)
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    assert client.post(PROCESS, files=files).status_code == 200
    assert client.post(PROCESS, files=files).status_code == 200
    blocked = client.post(PROCESS, files=files)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    assert quota.await_count == 2


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_unconfigured_model_does_not_use_daily_quota(quota, monkeypatch, route):
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    with monkeypatch.context() as unavailable:
        for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            unavailable.setattr(settings, key, SecretStr(""))
        rejected = client.post(route, files=files)
    assert rejected.status_code == 503
    assert rejected.json()["code"] == "model_not_configured"
    quota.assert_not_awaited()
    assert not settings.DAILY_QUOTA_DB.exists()
    assert client.post(route, files=files).status_code == 200
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
@pytest.mark.parametrize("code", ["corrupt_pdf", "page_limit_exceeded", "page_too_large"])
def test_invalid_pdf_does_not_use_daily_quota(quota, monkeypatch, route, code):
    client = TestClient(app)
    good_pdf = create_synthetic_pdf(1)
    with monkeypatch.context() as restricted:
        invalid_pdf = good_pdf
        if code == "corrupt_pdf":
            invalid_pdf = b"%PDF-1.4\nThis is not a PDF document."
        elif code == "page_limit_exceeded":
            restricted.setattr(settings, "MAX_PAGES_PER_DOCUMENT", 1)
            invalid_pdf = create_synthetic_pdf(2)
        else:
            restricted.setattr(settings, "MAX_PAGE_DIMENSION_POINTS", 800)
        rejected = client.post(route, files={"file": ("bad.pdf", invalid_pdf, "application/pdf")})
    assert rejected.status_code == 400
    assert rejected.json()["code"] == code
    quota.assert_not_awaited()
    assert not settings.DAILY_QUOTA_DB.exists()
    assert client.post(route, files={"file": ("good.pdf", good_pdf, "application/pdf")}).status_code == 200
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_pdf_validation_timeout_does_not_use_daily_quota(quota, monkeypatch, route):
    monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", 0)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}

    response = TestClient(app).post(route, files=files)

    assert response.status_code == 504
    assert response.json()["code"] == "processing_timeout"
    quota.assert_not_awaited()
    assert not settings.DAILY_QUOTA_DB.exists()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_openapi_describes_daily_quota_errors(route):
    responses = app.openapi()["paths"][route]["post"]["responses"]
    assert "daily document limit exceeded" in responses["429"]["description"]
    assert "daily quota storage unavailable" in responses["503"]["description"]


def test_daily_limit_fits_sqlite_integer():
    assert Settings(DAILY_DOCUMENT_LIMIT=2**63 - 1).DAILY_DOCUMENT_LIMIT == 2**63 - 1
    with pytest.raises(ValidationError, match="DAILY_DOCUMENT_LIMIT"):
        Settings(DAILY_DOCUMENT_LIMIT=2**63)


def _reserve_in_worker(path):
    settings.DAILY_QUOTA_DB = path
    settings.DAILY_DOCUMENT_LIMIT = 1
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        return reserve_document("192.0.2.1")


def test_quota_survives_worker_restart(tmp_path):
    for expected in (0, 86400):
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as worker:
            assert worker.submit(_reserve_in_worker, tmp_path / "quota.sqlite3").result() == expected


def test_atomic_reservations_and_midnight_reset(quota):
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(reserve_document, ["192.0.2.1"] * 8))
        assert sorted(results) == [0] + [1] * 7
        clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
        assert reserve_document("192.0.2.1") == 0
        clock.now.assert_called_with(UTC)


def test_disabled_quota_creates_no_database(quota, monkeypatch):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 0)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    assert TestClient(app).post(PROCESS, files=files).status_code == 200
    quota.assert_awaited_once()
    assert not settings.DAILY_QUOTA_DB.exists()


def test_cache_hit_remains_available_after_daily_limit(quota, monkeypatch):
    monkeypatch.setattr(document_cache, "enabled", True)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    client = TestClient(app)
    assert client.post(PROCESS, files=files).status_code == 200
    cached = client.post(PROCESS, files=files)
    assert cached.status_code == 200
    assert cached.headers["X-Cache-Status"] == "HIT"
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_unavailable_database_blocks_extraction(quota, tmp_path, monkeypatch, route):
    monkeypatch.setattr(settings, "DAILY_QUOTA_DB", tmp_path)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    response = TestClient(app).post(route, files=files)
    assert response.status_code == 503
    assert response.json()["code"] == "quota_unavailable"
    quota.assert_not_awaited()
