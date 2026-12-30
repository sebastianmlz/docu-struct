"""Unit tests for the in-memory telemetry and Prometheus metrics collector."""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from docustruct.core.telemetry import LATENCY_BUCKETS, InMemoryMetricsRegistry, telemetry_registry
from docustruct.main import app
from docustruct.schemas.document import PageExtraction
from docustruct.services.vision_extractor import ExtractionModelError, VisionExtractorService
from tests.test_api import create_synthetic_pdf

client = TestClient(app)


def test_cache_hit_does_not_count_pages_twice(monkeypatch):
    extract = AsyncMock(side_effect=[PageExtraction(page_number=i, blocks=[]) for i in (1, 2)])
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    files = {"file": ("synthetic.pdf", create_synthetic_pdf(2), "application/pdf")}
    before = telemetry_registry.to_json()
    for status in ("MISS", "HIT"):
        response = client.post("/api/v1/documents/process", files=files)
        assert response.status_code == 200
        assert response.headers["X-Cache-Status"] == status
        assert telemetry_registry.to_json()["total_pages_rasterized"] == before["total_pages_rasterized"] + 2
    assert telemetry_registry.to_json()["total_documents_processed"] == before["total_documents_processed"] + 2


def test_extraction_failure_still_counts_rendered_pages(monkeypatch):
    monkeypatch.setattr(VisionExtractorService, "aextract_page", AsyncMock(side_effect=ExtractionModelError("failed")))
    files = {"file": ("synthetic.pdf", create_synthetic_pdf(2), "application/pdf")}
    before = telemetry_registry.to_json()
    response = client.post("/api/v1/documents/process", files=files)
    assert response.status_code == 502
    assert telemetry_registry.to_json()["total_pages_rasterized"] == before["total_pages_rasterized"] + 2
    assert telemetry_registry.to_json()["total_documents_processed"] == before["total_documents_processed"]


def test_telemetry_registry_record_methods():
    reg = InMemoryMetricsRegistry()

    reg.record_request("POST", "/api/v1/documents/process", 200, 0.45)
    reg.record_request("GET", "/api/v1/health", 200, 0.01)
    reg.set_active_concurrency(2)
    for _ in range(4):
        reg.record_page_rasterized()
    reg.record_document_processed()
    reg.record_cache_hit()
    reg.record_cache_miss()
    reg.record_ratelimit_rejection()
    reg.record_concurrency_rejection()
    reg.record_model_retry()

    summary = reg.to_json()
    assert summary["active_concurrency_jobs"] == 2
    assert summary["total_documents_processed"] == 1
    assert summary["total_pages_rasterized"] == 4
    assert summary["cache"]["hits"] == 1
    assert summary["cache"]["misses"] == 1
    assert summary["security_rejections"]["ratelimit_429"] == 1
    assert summary["security_rejections"]["concurrency_503"] == 1
    assert summary["model_retries"] == 1
    assert len(summary["requests"]) >= 2


def test_prometheus_exposition_format():
    reg = InMemoryMetricsRegistry()
    reg.record_request("POST", "/api/v1/documents/process", 200, 1.25)
    reg.record_cache_hit()

    expo = reg.generate_prometheus_exposition()
    assert "# HELP docustruct_uptime_seconds" in expo
    assert "# TYPE docustruct_uptime_seconds gauge" in expo
    assert "docustruct_concurrency_active_jobs 0" in expo
    assert "docustruct_cache_hits_total 1" in expo
    assert 'docustruct_http_requests_total{method="POST",endpoint="/api/v1/documents/process",status="200"} 1' in expo
    assert "docustruct_http_request_duration_seconds_bucket" in expo
    assert expo.endswith("\n")


def _samples(exposition: str, family_name: str):
    """Samples of one metric family, read with the official Prometheus parser."""
    families = {family.name: family for family in text_string_to_metric_families(exposition)}
    return families[family_name].samples


def test_prometheus_labels_round_trip():
    reg = InMemoryMetricsRegistry()
    method = 'GET"\\\n'
    endpoint = '/"\\\ninjected 1'
    reg.record_request(method, endpoint, 200, 1)
    (sample,) = _samples(reg.generate_prometheus_exposition(), "docustruct_http_requests")
    assert sample.labels == {"method": method, "endpoint": endpoint, "status": "200"}


def test_uptime_ignores_wall_clock_changes():
    with patch("docustruct.core.telemetry.time") as clock:
        clock.time.side_effect = [100, 50, 50]
        clock.monotonic.side_effect = [10, 15, 15]
        reg = InMemoryMetricsRegistry()
        assert reg.to_json()["uptime_seconds"] == 5
        assert _samples(reg.generate_prometheus_exposition(), "docustruct_uptime_seconds")[0].value == 5


def test_latency_histogram_counts_each_request_once():
    reg = InMemoryMetricsRegistry()
    durations = (0.01, 0.1, 0.3, 200.0, 600.0, 1800.0, 1801.0)
    for duration in durations:
        reg.record_request("GET", "/api/v1/health", 200, duration)

    samples = _samples(reg.generate_prometheus_exposition(), "docustruct_http_request_duration_seconds")
    buckets = [(float(s.labels["le"]), s.value) for s in samples if s.name.endswith("_bucket")]
    totals = {s.name.rsplit("_", 1)[1]: s.value for s in samples if not s.name.endswith("_bucket")}

    counts = [count for _, count in buckets]
    assert counts == sorted(counts)
    assert dict(buckets)[float("inf")] == totals["count"] == len(durations)
    assert dict(buckets)[600] == 5
    assert dict(buckets)[1800] == 6
    assert buckets == [(limit, sum(d <= limit for d in durations)) for limit in (*LATENCY_BUCKETS, float("inf"))]
    assert totals["sum"] == 4401.41


def test_endpoint_label_is_the_route_template(monkeypatch):
    """Clients cannot create label values or break the format with the path they request."""
    monkeypatch.setattr("docustruct.main.telemetry_registry", InMemoryMetricsRegistry())
    monkeypatch.setattr("docustruct.core.config.settings.METRICS_ENABLED", True)

    client.get("/api/v1/health")
    client.get("/api/v1/documents/process")
    client.post("/api/v1/documents/process")
    client.get("/docs")
    client.get("/static/js/app.js")
    client.get("/static/missing.js")
    client.get("/missing")
    client.get("/hostile%22%7D%201%0Ainjected%5C")

    samples = _samples(client.get("/metrics").text, "docustruct_http_requests")
    requests = {(s.labels["method"], s.labels["endpoint"], s.labels["status"]): s.value for s in samples}

    assert requests == {
        ("GET", "/api/v1/health", "200"): 1,
        ("GET", "/api/v1/documents/process", "405"): 1,
        ("POST", "/api/v1/documents/process", "422"): 1,
        ("GET", "/docs", "200"): 1,
        ("GET", "/static", "200"): 1,
        ("GET", "/static", "404"): 1,
        ("GET", "unmatched", "404"): 2,
    }


def test_http_endpoint_metrics(monkeypatch):
    monkeypatch.setattr("docustruct.core.config.settings.METRICS_ENABLED", True)
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert "docustruct_uptime_seconds" in response.text
    assert "docustruct_concurrency_active_jobs" in response.text


def test_http_endpoint_telemetry_json(monkeypatch):
    monkeypatch.setattr("docustruct.core.config.settings.METRICS_ENABLED", True)
    response = client.get("/api/v1/telemetry")
    assert response.status_code == 200
    payload = response.json()
    assert "uptime_seconds" in payload
    assert "active_concurrency_jobs" in payload
    assert "cache" in payload
    assert "requests" in payload
