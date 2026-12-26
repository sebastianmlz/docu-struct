"""Measure local demo limits with a fresh server and mocked extraction."""

import asyncio
import os
import socket
from contextlib import chdir
from multiprocessing import get_context
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch


def serve(listener: socket.socket) -> None:
    import uvicorn

    from docustruct.main import app
    from docustruct.schemas.document import PageExtraction

    async def extract(**kwargs):
        if extract_mock.await_count > 1:
            await asyncio.sleep(15)
        return PageExtraction(page_number=kwargs["page_number"], blocks=[])

    with patch("docustruct.api.v1.documents.VisionExtractorService", autospec=True) as service:
        extract_mock = service.return_value.aextract_page
        extract_mock.side_effect = extract
        uvicorn.Server(uvicorn.Config(app)).run(sockets=[listener])


def measure() -> None:
    import httpx

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = get_context("spawn").Process(target=serve, args=(listener,))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/api/v1/"
        with httpx.Client(base_url=url, timeout=60, trust_env=False) as client:
            start = perf_counter()
            server.start()
            try:
                health = client.get("health")
                health.raise_for_status()
                print(f"Startup to health: {perf_counter() - start:.3f} s")

                from tests.test_api import create_synthetic_pdf

                pdf = create_synthetic_pdf()
                before, eof = pdf.rsplit(b"startxref", 1)
                limit = 25 * 1024 * 1024
                large = before + b" " * (limit - len(pdf)) + b"startxref" + eof
                for data, expected in [(large, 200), (large + b" ", 413), (pdf, 504)]:
                    start = perf_counter()
                    response = client.post("documents/process", files={"file": ("demo.pdf", data, "application/pdf")})
                    elapsed = perf_counter() - start
                    print(f"{len(data)} bytes: HTTP {response.status_code} in {elapsed:.3f} s")
                    if response.status_code != expected:
                        raise RuntimeError(f"Expected HTTP {expected}")
            finally:
                server.terminate()
                server.join()


if __name__ == "__main__":
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1",
        GEMINI_API_KEY="",
        GOOGLE_API_KEY="",
        OPENAI_API_KEY="",
        LANGCHAIN_API_KEY="",
        LANGSMITH_API_KEY="",
        LANGSMITH_TRACING_V2="false",
        LANGCHAIN_TRACING_V2="false",
        LANGSMITH_TRACING="false",
        LANGCHAIN_TRACING="false",
        DAILY_DOCUMENT_LIMIT="0",
        CACHE_ENABLED="false",
        DOCUMENT_TIMEOUT_SECONDS="10",
        MAX_UPLOAD_SIZE_MB="25",
        RATE_LIMIT_PROCESS_PER_MINUTE="10",
    )
    # Pydantic also looks for .env in the working directory of both processes.
    with TemporaryDirectory() as directory, chdir(directory):
        measure()
