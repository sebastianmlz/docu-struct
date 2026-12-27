"""OpenAPI contract completeness and exported schema drift checks."""

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from docustruct.core.config import settings
from docustruct.main import app
from docustruct.schemas.api_response import (
    ApiError,
    DocumentProcessResponse,
    HealthResponse,
    ProcessingStatus,
    StreamEvent,
    TelemetryResponse,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENAPI_PATH = REPO_ROOT / "openapi.json"

client = TestClient(app)


def _collect_refs(node: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            refs.add(node["$ref"])
        for value in node.values():
            refs.update(_collect_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.update(_collect_refs(item))
    return refs


def test_exported_openapi_matches_app_schema():
    assert OPENAPI_PATH.exists(), "openapi.json is missing; run `uv run poe openapi`."
    exported = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    assert exported == app.openapi(), "openapi.json is out of date; run `uv run poe openapi`."


def test_openapi_describes_every_endpoint_and_response():
    spec = app.openapi()
    schemas = spec["components"]["schemas"]

    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    assert "StreamEvent" in schemas

    expected_statuses = {
        ("/api/v1/documents/process", "post"): {"200", "400", "413", "422", "429", "500", "502", "503", "504"},
        ("/api/v1/documents/process/stream", "post"): {"200", "400", "413", "422", "429", "500", "503", "504"},
        ("/api/v1/health", "get"): {"200", "500"},
        ("/api/v1/tables/export/{format}", "post"): {"200", "413", "422", "429", "500"},
        ("/metrics", "get"): {"200", "404", "500"},
        ("/api/v1/telemetry", "get"): {"200", "404", "500"},
    }

    actual_operations = {
        (path, method)
        for path, methods in spec["paths"].items()
        for method in methods
        if method in {"get", "post", "put", "patch", "delete"}
    }
    assert actual_operations == set(expected_statuses)

    for (path, method), statuses in expected_statuses.items():
        responses = spec["paths"][path][method]["responses"]
        assert set(responses) == statuses
        for code, response in responses.items():
            assert response.get("description")
            content = response.get("content")
            assert content, f"{method.upper()} {path} {code} is missing response content"
            for media_type, media_spec in content.items():
                schema = media_spec.get("schema")
                assert schema, f"{method.upper()} {path} {code} ({media_type}) has an empty schema"
                if int(code) >= 400:
                    assert schema == {"$ref": "#/components/schemas/ApiError"}

    stream_200 = spec["paths"]["/api/v1/documents/process/stream"]["post"]["responses"]["200"]
    assert stream_200["content"]["application/x-ndjson"]["schema"] == {"$ref": "#/components/schemas/StreamEvent"}
    assert "X-Cache-Status" in stream_200["headers"]
    assert "X-Accel-Buffering" in stream_200["headers"]

    process_responses = spec["paths"]["/api/v1/documents/process"]["post"]["responses"]
    assert "X-Cache-Status" in process_responses["200"]["headers"]
    assert "Retry-After" in process_responses["429"]["headers"]
    assert "Retry-After" in process_responses["503"]["headers"]

    stream_responses = spec["paths"]["/api/v1/documents/process/stream"]["post"]["responses"]
    assert "Retry-After" in stream_responses["429"]["headers"]
    assert "Retry-After" in stream_responses["503"]["headers"]

    export = spec["paths"]["/api/v1/tables/export/{format}"]["post"]
    assert "Retry-After" in export["responses"]["429"]["headers"]
    assert export["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TablePayload"
    }
    assert set(export["responses"]["200"]["content"]) == {
        "text/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }

    discriminator = schemas["StreamEvent"]["discriminator"]
    assert discriminator["propertyName"] == "type"
    for target_ref in discriminator["mapping"].values():
        target_name = target_ref.removeprefix("#/components/schemas/")
        assert "type" in schemas[target_name].get("required", []), f"{target_name} must require 'type'"

    metrics_200 = spec["paths"]["/metrics"]["get"]["responses"]["200"]
    assert metrics_200["content"]["text/plain; version=0.0.4; charset=utf-8"]["schema"] == {"type": "string"}

    for ref in _collect_refs(spec):
        prefix = "#/components/schemas/"
        assert ref.startswith(prefix), f"Unexpected OpenAPI ref: {ref}"
        assert ref.removeprefix(prefix) in schemas, f"Dangling OpenAPI ref: {ref}"


def test_runtime_responses_match_declared_schemas(monkeypatch):
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    HealthResponse.model_validate(health.json())

    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    telemetry = client.get("/api/v1/telemetry")
    assert telemetry.status_code == 200
    TelemetryResponse.model_validate(telemetry.json())

    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    for path in ("/metrics", "/api/v1/telemetry"):
        disabled_metrics = client.get(path)
        assert disabled_metrics.status_code == 404
        assert ApiError.model_validate(disabled_metrics.json()).code == "metrics_disabled"


def test_stream_event_schema_validates_all_event_types():
    adapter = TypeAdapter(StreamEvent)
    progress = adapter.validate_python({"type": "progress", "completed_pages": 1, "total_pages": 2})
    assert progress.type == "progress"

    result = adapter.validate_python(
        {
            "type": "result",
            "result": DocumentProcessResponse(status=ProcessingStatus.SUCCESS, message="OK").model_dump(mode="json"),
        }
    )
    assert result.type == "result"

    error = adapter.validate_python(
        {
            "type": "error",
            "error": {"code": "extraction_failed", "message": "Could not extract any pages."},
        }
    )
    assert error.type == "error"
