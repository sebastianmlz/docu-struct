"""Model errors with the real clients of both providers, against a local HTTP server."""

import json
import socket
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.runnables import RunnableLambda
from pydantic import SecretStr

from docustruct.core.config import settings
from docustruct.core.logging import setup_logging
from docustruct.main import app
from docustruct.services import vision_extractor
from docustruct.services.vision_extractor import ExtractionModelError, VisionExtractorService
from tests.test_api import create_synthetic_pdf

# A text that exists nowhere else: finding it means that document content got through.
MARK = "ZQXMARK7319"
MODELS = {"google": "gemini-3.8-flash", "openai": "gpt-4o"}
CLIENT_MESSAGE = "No se pudo extraer la página 1 con el modelo multimodal."

VALID_OUTPUT = json.dumps(
    {
        "page_number": 1,
        "page_summary": MARK,
        "blocks": [
            {
                "reading_order_index": 1,
                "block_type": "table",
                "table_data": {
                    "caption": MARK,
                    "headers": [MARK],
                    "rows": [[MARK]],
                    "split_metadata": {"table_id": "table_1"},
                },
            }
        ],
    }
)
INVALID_OUTPUT = json.dumps({"page_number": MARK, "blocks": []})
# Some OpenAI-compatible servers answer with a list of parts, where a text is expected.
CONTENT_AS_PARTS = [{"type": "text", "text": MARK}]


class FakeProvider(ThreadingHTTPServer):
    """Answers every request with `reply`: an HTTP status, a message content, "close" or "silent"."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakeProviderHandler)
        self.reply: int | str | list[dict[str, str]] = 500
        self.headers: dict[str, str] = {}
        self.requests = 0
        self.stopped = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class FakeProviderHandler(BaseHTTPRequestHandler):
    server: FakeProvider

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        self.server.requests += 1
        self.rfile.read(int(self.headers["content-length"]))
        reply = self.server.reply
        body: dict[str, object]
        if reply == "silent":
            self.server.stopped.wait(timeout=30)
        if reply in ("close", "silent"):
            self.close_connection = True
            return

        if isinstance(reply, int):
            status, body = reply, {"error": {"code": reply, "message": f"Provider error: {MARK}"}}
        elif self.path.endswith("/chat/completions"):
            message = {"role": "assistant", "content": reply}
            status, body = 200, {"choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
        else:
            content = {"role": "model", "parts": [{"text": reply}]}
            status, body = 200, {"candidates": [{"content": content, "finishReason": "STOP"}]}

        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        for name, value in self.server.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def provider(monkeypatch):
    """A local server that both clients call, with settings and environment that ignore the developer's ones."""
    server = FakeProvider()
    # `shutdown` waits for the next poll, which is 0.5 s apart by default.
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setattr(settings, name, SecretStr("fake-key"))
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", f"{server.url}/v1")
    monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", 60)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", server.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for name in (
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_GENAI_CLIENT_MODE",
        "GOOGLE_GENAI_HTTP_CLIENT",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "LANGCHAIN_GOOGLE_USE_INTERACTIONS_API",
    ):
        monkeypatch.delenv(name, raising=False)

    yield server

    server.stopped.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def sleep(monkeypatch):
    """Replaces the wait between attempts, only in the service."""
    mock = AsyncMock()
    monkeypatch.setattr(vision_extractor, "asyncio", SimpleNamespace(sleep=mock))
    return mock


async def extract_with_real_client(monkeypatch, name, client_timeout=30, max_attempts=4):
    # The client is the one the service builds. Only its time limit changes.
    monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", client_timeout)
    llm = VisionExtractorService(model_name=MODELS[name])._get_llm()
    if name == "google":
        llm.timeout = client_timeout
    service = VisionExtractorService(model_name=MODELS[name], llm_instance=llm)
    with pytest.raises(ExtractionModelError) as error:
        await service.aextract_page("data:image/jpeg;base64,dGVzdA==", 1, 1, max_attempts=max_attempts)
    return error.value


def assert_no_provider_text(error):
    assert str(error) == CLIENT_MESSAGE
    assert MARK not in "".join(traceback.format_exception(error))


@pytest.mark.parametrize("reply", [400, 401, INVALID_OUTPUT], ids=["400", "401", "invalid_output"])
@pytest.mark.parametrize("name", MODELS)
async def test_permanent_error_is_not_retried(provider, sleep, monkeypatch, name, reply):
    provider.reply = reply

    error = await extract_with_real_client(monkeypatch, name)

    assert provider.requests == 1
    assert sleep.await_count == 0
    assert_no_provider_text(error)


@pytest.mark.parametrize("reply", [429, 500, 503, "close", "silent"])
@pytest.mark.parametrize("name", MODELS)
async def test_transient_error_is_retried_only_by_the_service(provider, sleep, monkeypatch, name, reply):
    provider.reply = reply

    error = await extract_with_real_client(monkeypatch, name, client_timeout=0.5 if reply == "silent" else 30)

    # More than 4 requests would mean that the client retries on its own too.
    assert provider.requests == 4
    assert sleep.await_count == 3
    assert_no_provider_text(error)


@pytest.mark.parametrize("name", MODELS)
async def test_refused_connection_is_retried(provider, sleep, monkeypatch, name):
    # A port that was free a moment ago, with nothing listening on it.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{probe.getsockname()[1]}"
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", f"{url}/v1")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", url)

    error = await extract_with_real_client(monkeypatch, name, max_attempts=2)

    assert sleep.await_count == 1
    assert_no_provider_text(error)


@pytest.mark.parametrize(
    ("message", "expected_wait"),
    [("Please retry in 5s", 6.0), ("'retryDelay': '90s'", 60.0), ("retry in . s", None)],
)
async def test_wait_requested_by_the_provider(sleep, message, expected_wait):
    llm = MagicMock()
    llm.with_structured_output.return_value = RunnableLambda(MagicMock(side_effect=ModelRateLimitError(message)))

    with pytest.raises(ExtractionModelError):
        await VisionExtractorService(llm_instance=llm).aextract_page("uri", 1, 1, max_attempts=2)

    wait = sleep.await_args.args[0]
    if expected_wait is None:
        # No usable number: the exponential wait, 3 s with 20% of jitter.
        assert 2.4 <= wait <= 3.6
    else:
        assert wait == expected_wait


@pytest.mark.parametrize(
    ("name", "header", "reply", "expected_wait"),
    [
        ("openai", "7", 429, 8.0),
        ("openai", "120", 503, 60.0),
        ("google", "7", 503, 8.0),
        # Not a number of seconds: the exponential wait is used.
        ("openai", "Wed, 21 Oct 2026 07:28:00 GMT", 429, None),
        ("openai", "nan", 429, None),
    ],
)
async def test_wait_from_the_retry_after_header(provider, sleep, monkeypatch, name, header, reply, expected_wait):
    provider.reply = reply
    provider.headers = {"Retry-After": header}

    await extract_with_real_client(monkeypatch, name, max_attempts=2)

    wait = sleep.await_args.args[0]
    if expected_wait is None:
        assert 2.4 <= wait <= 3.6
    else:
        assert wait == expected_wait


LOG_CASES = [
    pytest.param(name, reply, status_code, id=f"{name}-{case}")
    for name in MODELS
    for case, reply, status_code in [
        ("success", VALID_OUTPUT, 200),
        ("permanent_error", 400, 502),
        ("invalid_output", INVALID_OUTPUT, 502),
        ("exhausted_retries", 503, 502),
    ]
]
LOG_CASES.append(pytest.param("openai", CONTENT_AS_PARTS, 502, id="openai-content_as_parts"))


@pytest.mark.parametrize(("name", "reply", "status_code"), LOG_CASES)
def test_logs_never_include_document_content(
    provider, sleep, monkeypatch, capsys, recwarn, restore_logging, name, reply, status_code
):
    provider.reply = reply
    monkeypatch.setattr(settings, "OPENAI_MODEL", MODELS[name])
    monkeypatch.setattr(settings, "DEBUG", True)
    monkeypatch.setattr(settings, "JSON_LOGS_ENABLED", False)
    # After capsys, so the handler writes to the captured stream.
    setup_logging()

    response = TestClient(app).post(
        "/api/v1/documents/process", files={"file": (f"{MARK}.pdf", create_synthetic_pdf(), "application/pdf")}
    )

    assert response.status_code == status_code
    if status_code != 200:
        assert MARK not in response.text
    output = capsys.readouterr()
    logs = output.out + output.err
    assert "[docustruct." in logs
    # The postprocessor still logs the file name. It changes in another branch.
    leaks = [line for line in logs.splitlines() if MARK in line and "[docustruct.postprocessor:" not in line]
    assert leaks == []
    assert not [warning for warning in recwarn if MARK in str(warning.message)]
