"""Smoke tests for settings and environment configuration."""

import subprocess
import sys

from docustruct.core.config import Settings


def test_default_settings_loaded(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("PDF_RENDER_DPI", raising=False)
    monkeypatch.delenv("DAILY_DOCUMENT_LIMIT", raising=False)
    settings = Settings(_env_file=None)
    assert settings.PROJECT_NAME == "DocuStruct - Heterogeneous Document Analyzer"
    assert settings.OPENAI_MODEL == "gemini-3.5-flash-lite"
    assert settings.PDF_RENDER_DPI == 150
    assert settings.DAILY_DOCUMENT_LIMIT == 0
    assert settings.MAX_UPLOAD_SIZE_MB == 25
    assert settings.max_upload_size_bytes == 25 * 1024 * 1024


def test_test_settings_fixture(test_settings: Settings):
    assert test_settings.DEBUG is True
    assert test_settings.PDF_RENDER_DPI == 72
    assert test_settings.is_openai_configured is True


def test_provider_resolution_for_different_models():
    """Resolve each provider from its model name."""
    s = Settings(_env_file=None)
    assert s.get_provider_for_model("gemini-3.8-flash") == "google"
    assert s.get_provider_for_model("gpt-5.6-terra") == "openai"
    assert s.get_provider_for_model("gpt-4o") == "openai"


def test_dotenv_keeps_explicit_environment_and_fills_missing_values(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("PDF_RENDER_DPI=200\nMAX_PAGES_PER_DOCUMENT=8\n", encoding="utf-8")
    monkeypatch.setenv("PDF_RENDER_DPI", "144")
    monkeypatch.delenv("MAX_PAGES_PER_DOCUMENT", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "from docustruct.core.config import Settings; "
            "settings = Settings(_env_file=None); "
            "print(settings.PDF_RENDER_DPI, settings.MAX_PAGES_PER_DOCUMENT)",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "144 8"
