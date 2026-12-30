"""Smoke tests for settings and environment configuration."""

from importlib.util import module_from_spec, spec_from_file_location
from shutil import copyfile
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from docustruct.core import config
from docustruct.core.config import Settings


def test_process_settings_take_precedence_over_dotenv(tmp_path, monkeypatch):
    module_path = copyfile(config.__file__, tmp_path / "isolated_config.py")
    (tmp_path / ".env").write_text("PDF_RENDER_DPI=100\nDAILY_DOCUMENT_LIMIT=7\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    spec = spec_from_file_location("isolated_config", module_path)
    assert spec and spec.loader
    module = module_from_spec(spec)
    with patch.dict("os.environ", {"PDF_RENDER_DPI": "200"}, clear=True):
        spec.loader.exec_module(module)

    assert module.settings.PDF_RENDER_DPI == 200
    assert module.settings.DAILY_DOCUMENT_LIMIT == 7


def test_default_settings_loaded(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("PDF_RENDER_DPI", raising=False)
    monkeypatch.delenv("DAILY_DOCUMENT_LIMIT", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("RATE_LIMIT_EXPORT_PER_MINUTE", raising=False)
    settings = Settings(_env_file=None)
    assert settings.PROJECT_NAME == "DocuStruct - Heterogeneous Document Analyzer"
    assert settings.OPENAI_MODEL == "gemini-3.5-flash-lite"
    assert settings.PDF_RENDER_DPI == 150
    assert settings.DAILY_DOCUMENT_LIMIT == 0
    assert settings.DATABASE_URL.get_secret_value() == ""
    assert settings.RATE_LIMIT_EXPORT_PER_MINUTE == 10
    assert settings.MAX_UPLOAD_SIZE_MB == 25
    assert settings.max_upload_size_bytes == 25 * 1024 * 1024


def test_database_url_is_secret(monkeypatch):
    database_url = (
        "postgresql://user:synthetic-credential@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    )
    monkeypatch.setenv("DATABASE_URL", database_url)
    loaded = Settings(_env_file=None)
    assert loaded.DATABASE_URL.get_secret_value() == database_url
    assert "synthetic-credential" not in repr(loaded)
    assert "synthetic-credential" not in loaded.model_dump_json()


@pytest.mark.parametrize("limit", [0, 121])
def test_invalid_export_rate_limit(limit):
    with pytest.raises(ValidationError, match="RATE_LIMIT_EXPORT_PER_MINUTE"):
        Settings(_env_file=None, RATE_LIMIT_EXPORT_PER_MINUTE=limit)


def test_test_settings_fixture(test_settings: Settings):
    assert test_settings.DEBUG is True
    assert test_settings.PDF_RENDER_DPI == 72
    assert test_settings.is_openai_configured is True


@pytest.mark.parametrize("provider", ["auto", "google", "openai"])
def test_valid_provider(provider):
    assert provider == Settings(_env_file=None, LLM_PROVIDER=provider).LLM_PROVIDER


@pytest.mark.parametrize("effort", ["low", "medium", "high", None])
def test_valid_reasoning_effort(effort):
    assert effort == Settings(_env_file=None, OPENAI_REASONING_EFFORT=effort).OPENAI_REASONING_EFFORT


@pytest.mark.parametrize("field", ["LLM_PROVIDER", "OPENAI_REASONING_EFFORT"])
def test_invalid_model_setting(monkeypatch, field):
    monkeypatch.setenv(field, "invalid")
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None)


def test_provider_resolution_for_different_models():
    """Resolve each provider from its model name."""
    s = Settings(_env_file=None)
    assert s.get_provider_for_model("gemini-3.8-flash") == "google"
    assert s.get_provider_for_model("gpt-5.6-terra") == "openai"
    assert s.get_provider_for_model("gpt-4o") == "openai"
