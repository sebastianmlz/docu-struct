import runpy
from unittest.mock import patch

import pytest

from docustruct.core.config import settings

DOCKER_HOST = "0.0.0.0"  # noqa: S104 - Expected bind address in Docker.


@pytest.mark.parametrize(
    ("args", "host", "port", "reload"),
    [
        ([], DOCKER_HOST, 8000, False),
        (["--port", "9123"], DOCKER_HOST, 9123, False),
        (["--reload"], "127.0.0.1", 8000, True),
    ],
)
def test_server_startup(args: list[str], host: str, port: int, reload: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS", 37)
    monkeypatch.setattr("sys.argv", ["docustruct.server", *args])
    with patch("uvicorn.run") as run:
        runpy.run_module("docustruct.server", run_name="__main__")

    run.assert_called_once_with(
        "docustruct.server:cli_app",
        host=host,
        port=port,
        reload=reload,
        access_log=reload,
        proxy_headers=False,
        timeout_graceful_shutdown=37,
    )
