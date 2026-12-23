"""Start Uvicorn with the application's shutdown timeout."""

import argparse

import uvicorn

from docustruct.core.config import settings


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="Run locally with reload and access logs.")
    args = parser.parse_args()

    uvicorn.run(
        "docustruct.main:app",
        host="127.0.0.1" if args.reload else "0.0.0.0",  # noqa: S104 - Docker exposes the service on all interfaces.
        port=args.port,
        reload=args.reload,
        access_log=args.reload,
        proxy_headers=False,
        timeout_graceful_shutdown=settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
    )


if __name__ == "__main__":
    main()
