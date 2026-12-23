"""Exercise the real Uvicorn shutdown path in a separate process."""

import asyncio
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def run_server() -> None:
    import uvicorn

    from docustruct import server
    from docustruct.core.security import concurrency_guard
    from docustruct.schemas.document import PageExtraction
    from docustruct.services.vision_extractor import VisionExtractorService

    startup = uvicorn.Server.startup

    async def start_local(self, sockets=None):
        self.config.host = "127.0.0.1"
        await startup(self, sockets=sockets)
        print("PORT", self.servers[0].sockets[0].getsockname()[1])

    async def extract(*args, **kwargs):
        assert concurrency_guard.active_jobs == 1
        start = time.monotonic()
        signal.raise_signal(signal.SIGINT if sys.platform == "win32" else signal.SIGTERM)
        print("STOPPING")
        try:
            if server.settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS == 1:
                await asyncio.sleep(30)
            else:
                await asyncio.to_thread(sys.stdin.readline)
        except asyncio.CancelledError:
            print("CANCELLED", time.monotonic() - start)
            raise
        return PageExtraction(page_number=1, blocks=[])

    with (
        patch.object(uvicorn.Server, "startup", start_local),
        patch.object(VisionExtractorService, "aextract_page", extract),
    ):
        server.main()


async def wait_for_line(stream: asyncio.StreamReader, prefix: bytes) -> bytes:
    async with asyncio.timeout(60):
        while line := await stream.readline():
            if line.startswith(prefix):
                return line.strip()
    pytest.fail(f"Server exited before {prefix!r}")


async def wait_for_listener_to_close(port: int) -> None:
    while True:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except ConnectionRefusedError:
            return
        writer.close()
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("timeout", [1, 6], ids=["cancel", "finish"])
async def test_shutdown_with_active_document(timeout: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_api import create_synthetic_pdf

    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("MAX_PAGE_DIMENSION_POINTS", "1000")
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS", str(timeout))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(Path(__file__).resolve()),
        "--port",
        "0",
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout and process.stdin
    try:
        port = int((await wait_for_line(process.stdout, b"PORT ")).split()[1])
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client:
            files = {"file": ("synthetic.pdf", create_synthetic_pdf(), "application/pdf")}
            upload = asyncio.create_task(client.post("/api/v1/documents/process", files=files))
            try:
                await wait_for_line(process.stdout, b"STOPPING")
                if timeout == 1:
                    async with asyncio.timeout(5):
                        cancelled = await wait_for_line(process.stdout, b"CANCELLED ")
                        assert 0.9 <= float(cancelled.split()[1]) < 2.5
                        await process.wait()
                else:
                    async with asyncio.timeout(5):
                        await wait_for_listener_to_close(port)
                        assert not upload.done()
                        process.stdin.write(b"finish\n")
                        response = await upload
                        assert response.status_code == 200
                        assert response.json()["status"] == "success"
                        assert response.json()["metrics"]["total_pages_processed"] == 1
                        assert response.json()["data"]["filename"] == "synthetic.pdf"
                    await asyncio.wait_for(process.wait(), timeout=5)
            finally:
                upload.cancel()
                with suppress(asyncio.CancelledError, httpx.TransportError):
                    await upload
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


if __name__ == "__main__":
    run_server()
