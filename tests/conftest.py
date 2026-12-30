"""Pytest shared fixtures and test configuration."""

import logging
import warnings

import pytest
from langsmith.utils import get_env_var
from pydantic import SecretStr

from docustruct.core.config import Settings


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        DEBUG=True,
        OPENAI_API_KEY=SecretStr("sk-test-key-mock-12345"),
        MAX_UPLOAD_SIZE_MB=5,
        MAX_PAGES_PER_DOCUMENT=5,
        PDF_RENDER_DPI=72,
    )


@pytest.fixture(autouse=True)
def reset_in_memory_state(monkeypatch):
    """Clear the rate limiters and cache between tests."""
    from docustruct.core.cache import document_cache
    from docustruct.core.config import settings
    from docustruct.core.security import export_rate_limiter, rate_limiter

    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 0)
    monkeypatch.setattr(settings, "DATABASE_URL", SecretStr(""))
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", SecretStr("synthetic-key"))
    monkeypatch.setattr(settings, "GEMINI_API_KEY", SecretStr("synthetic-key"))
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", SecretStr(""))
    for limiter in (rate_limiter, export_rate_limiter):
        with limiter._lock:
            limiter._requests.clear()
    document_cache.clear()
    yield
    for limiter in (rate_limiter, export_rate_limiter):
        with limiter._lock:
            limiter._requests.clear()
    document_cache.clear()


@pytest.fixture(autouse=True)
def no_tracing(monkeypatch):
    """A developer's `.env` can turn LangSmith tracing on, which would send the test runs with a real key."""
    for name in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2"):
        monkeypatch.setenv(name, "false")
    # LangSmith caches the variables it reads.
    get_env_var.cache_clear()  # type: ignore[attr-defined]
    yield
    get_env_var.cache_clear()  # type: ignore[attr-defined]


@pytest.fixture
def restore_logging():
    """Undoes what `setup_logging` changes in the loggers and in the warning filters."""
    loggers = [logging.getLogger(name) for name in (None, "docustruct", "uvicorn.access")]
    saved = [(logger.level, logger.handlers[:]) for logger in loggers]
    with warnings.catch_warnings():
        yield
    for logger, (level, handlers) in zip(loggers, saved, strict=True):
        logger.setLevel(level)
        logger.handlers = handlers
