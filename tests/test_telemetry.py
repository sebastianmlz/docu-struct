"""Unit tests for the in-memory telemetry and Prometheus metrics collector."""

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from docustruct.core.telemetry import LATENCY_BUCKETS, InMemoryMetricsRegistry
from docustruct.main import app

client = TestClient(app)


def test_telemetry_registry_record_methods():
    """Valida los métodos de registro atómico del colector de telemetría."""
    reg = InMemoryMetricsRegistry()

    reg.record_request("POST", "/api/v1/documents/process", 200, 0.45)
    reg.record_request("GET", "/api/v1/health", 200, 0.01)
    reg.set_active_concurrency(2)
    reg.record_document_processed(pages_count=4)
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
    """Valida la generación de métricas compatibles con el estándar de texto plano de Prometheus."""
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


def test_latency_histogram_counts_each_request_once():
    reg = InMemoryMetricsRegistry()
    # One below the first limit, one equal to a limit, one between two and one above the last.
    for duration in (0.01, 0.1, 0.3, 200.0):
        reg.record_request("GET", "/api/v1/health", 200, duration)

    samples = _samples(reg.generate_prometheus_exposition(), "docustruct_http_request_duration_seconds")
    buckets = [(float(s.labels["le"]), s.value) for s in samples if s.name.endswith("_bucket")]
    totals = {s.name.rsplit("_", 1)[1]: s.value for s in samples if not s.name.endswith("_bucket")}

    counts = [count for _, count in buckets]
    assert counts == sorted(counts)
    assert dict(buckets)[float("inf")] == totals["count"] == 4
    assert buckets == list(zip((*LATENCY_BUCKETS, float("inf")), (1, 2, 2, 3, 3, 3, 3, 3, 3, 3, 3, 4), strict=True))
    assert totals["sum"] == 200.41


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


def test_http_endpoint_metrics():
    """Valida la respuesta del endpoint público /metrics a través de HTTP."""
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert "docustruct_uptime_seconds" in response.text
    assert "docustruct_concurrency_active_jobs" in response.text


def test_http_endpoint_telemetry_json():
    """Valida la respuesta del endpoint de telemetría en JSON /api/v1/telemetry."""
    response = client.get("/api/v1/telemetry")
    assert response.status_code == 200
    payload = response.json()
    assert "uptime_seconds" in payload
    assert "active_concurrency_jobs" in payload
    assert "cache" in payload
    assert "requests" in payload
