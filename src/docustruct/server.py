"""Start Uvicorn with the application's shutdown timeout."""

import argparse
import os
import threading

import uvicorn
from starlette.types import Receive, Scope, Send

from docustruct.core.config import settings


def _exit_if_rendering() -> None:
    from docustruct.services.pdf_converter import has_pending_conversions

    # Cancelling asyncio.to_thread cannot stop PDFium. Normal interpreter exit joins the blocked worker.
    if has_pending_conversions():
        os._exit(1)


async def cli_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Bound executor cleanup only in the standalone server, never in hosts embedding the FastAPI app."""
    from docustruct.main import app

    await app(scope, receive, send)
    if scope["type"] == "lifespan":
        # Uvicorn has already waited for requests. Give cancelled workers one second to finish cleanup.
        timer = threading.Timer(1, _exit_if_rendering)
        timer.daemon = True
        timer.start()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="Run locally with reload and access logs.")
    args = parser.parse_args()

    uvicorn.run(
        "docustruct.server:cli_app",
        host="127.0.0.1" if args.reload else "0.0.0.0",  # noqa: S104 - Docker exposes the service on all interfaces.
        port=args.port,
        reload=args.reload,
        access_log=args.reload,
        proxy_headers=False,
        timeout_graceful_shutdown=settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
    )


if __name__ == "__main__":
    main()
