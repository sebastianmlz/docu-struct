"""Unit tests for structured JSON logging and X-Request-ID trace propagation."""

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docustruct.core.logging import (
    RequestIdFilter,
    StructuredJSONFormatter,
    get_request_id,
    set_request_id,
    setup_logging,
)
from docustruct.main import app

client = TestClient(app)


def test_request_id_context_and_filter():
    set_request_id("test-corr-uuid-456")
    assert get_request_id() == "test-corr-uuid-456"

    log_filter = RequestIdFilter()
    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="Test message",
        args=(),
        exc_info=None,
    )
    assert log_filter.filter(record) is True
    assert vars(record)["request_id"] == "test-corr-uuid-456"


def test_structured_json_formatter():
    set_request_id("req-json-abc")
    formatter = StructuredJSONFormatter()

    record = logging.LogRecord(
        name="docustruct.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=42,
        msg="Test warning: %s",
        args=("resource busy",),
        exc_info=None,
    )
    record.request_id = "req-json-abc"

    output = formatter.format(record)
    parsed = json.loads(output)

    assert parsed["level"] == "WARNING"
    assert parsed["logger"] == "docustruct.test"
    assert parsed["message"] == "Test warning: resource busy"
    assert parsed["request_id"] == "req-json-abc"
    assert "timestamp" in parsed
    assert parsed["lineno"] == 42


def test_structured_json_formatter_with_exception():
    formatter = StructuredJSONFormatter()
    try:
        raise ValueError("Test error")
    except ValueError:
        import sys

        record = logging.LogRecord(
            name="docustruct.error",
            level=logging.ERROR,
            pathname=__file__,
            lineno=80,
            msg="Unexpected failure",
            args=(),
            exc_info=sys.exc_info(),
        )

    output = formatter.format(record)
    parsed = json.loads(output)
    assert "exception" in parsed
    assert "ValueError: Test error" in parsed["exception"]


def test_x_request_id_in_http_response_headers():
    """The server creates the ID when the client sends none."""
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert "x-request-id" in response.headers
    assert len(response.headers["x-request-id"]) > 10


def test_custom_x_request_id_is_preserved_and_propagated():
    custom_id = "client-trace-777-abc"
    response = client.get("/api/v1/health", headers={"X-Request-ID": custom_id})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == custom_id


def test_structured_json_formatter_with_extra_fields():
    formatter = StructuredJSONFormatter()
    record = logging.LogRecord(
        name="docustruct.extra",
        level=logging.INFO,
        pathname=__file__,
        lineno=105,
        msg="Operation complete",
        args=(),
        exc_info=None,
    )
    record.client_ip = "192.168.1.50"
    record.document_pages = 7
    record.path = Path("example")

    output = formatter.format(record)
    parsed = json.loads(output)
    assert "extra" in parsed
    assert parsed["extra"]["client_ip"] == "192.168.1.50"
    assert parsed["extra"]["document_pages"] == 7
    assert parsed["extra"]["path"] == "example"


def test_setup_logging_json_mode_and_console_mode():
    from unittest.mock import patch

    from docustruct.core.config import settings

    with patch.object(settings, "JSON_LOGS_ENABLED", True):
        setup_logging()
        root = logging.getLogger()
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, StructuredJSONFormatter)

    with patch.object(settings, "JSON_LOGS_ENABLED", False):
        setup_logging()
        root = logging.getLogger()
        assert len(root.handlers) == 1
        assert not isinstance(root.handlers[0].formatter, StructuredJSONFormatter)


@pytest.mark.parametrize(("debug", "level"), [(True, logging.DEBUG), (False, logging.INFO)])
def test_setup_logging_keeps_library_logs_at_warning(monkeypatch, restore_logging, debug, level):
    monkeypatch.setattr("docustruct.core.config.settings.DEBUG", debug)

    setup_logging()

    assert logging.getLogger("docustruct.api.documents").getEffectiveLevel() == level
    # At DEBUG these print requests and responses, which hold document content.
    for name in ("openai._base_client", "httpcore2", "google_genai._api_client", "langchain_google_genai"):
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING
