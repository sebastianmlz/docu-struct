from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from docustruct import main


@pytest.mark.parametrize("configured", [True, False])
def test_lifespan_reports_provider_status_and_shutdown(monkeypatch: pytest.MonkeyPatch, configured: bool) -> None:
    setup_logging = Mock()
    logger = Mock()
    monkeypatch.setattr(main, "setup_logging", setup_logging)
    monkeypatch.setattr(main, "logger", logger)
    monkeypatch.setattr(main.settings, "OPENAI_MODEL", "gpt-4o")
    if not configured:
        monkeypatch.setattr(main.settings, "OPENAI_API_KEY", SecretStr(""))
        monkeypatch.setattr(main.settings, "GEMINI_API_KEY", SecretStr(""))

    with TestClient(main.app):
        setup_logging.assert_called_once_with()
        logger.info.assert_any_call("Active model: %s", "gpt-4o")
        for provider in ("Google Gemini", "OpenAI"):
            assert (call(f"{provider} API key: set") in logger.info.call_args_list) == configured
        if configured:
            logger.warning.assert_not_called()
        else:
            logger.warning.assert_called_once_with("No API key for the active provider (%s)", "openai")
        assert call("Shutdown complete.") not in logger.info.call_args_list

    logger.info.assert_called_with("Shutdown complete.")
