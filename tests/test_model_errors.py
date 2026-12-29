"""Model errors with the real clients of both providers, against a local HTTP server."""

import asyncio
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
from pydantic import SecretStr, ValidationError

from docustruct.core.config import Settings, settings
from docustruct.core.logging import setup_logging
from docustruct.main import app
from docustruct.services import vision_extractor
from docustruct.services.vision_extractor import ExtractionModelError, VisionExtractorService
from tests.test_api import create_synthetic_pdf

# A text that exists nowhere else: finding it means that document content got through.
MARK = "ZQXMARK7319"
MODELS = {"google": "gemini-3.8-flash", "openai": "gpt-4o"}
CLIENT_MESSAGE = "The multimodal model could not extract page 1."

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
# The reason of each provider for an answer that the model finished.
STOP = {"google": "STOP", "openai": "stop"}
FIVE_BLOCKS = json.dumps(
    {
        "page_number": 1,
        "blocks": [
            {
                "reading_order_index": index,
                "block_type": "text_paragraph",
                "text_data": {"content": f"{MARK} paragraph {index}"},
            }
            for index in range(1, 6)
        ],
    }
)
# Cut inside the text of the third block. A parser that repairs JSON reads 3 blocks from it.
CUT_ANSWER = FIVE_BLOCKS[: FIVE_BLOCKS.index("paragraph 3")]
NOT_STOP = [
    ("google", "MAX_TOKENS"),
    ("google", "RECITATION"),
    ("google", "OTHER"),
    ("google", "SAFETY"),
    ("google", None),
    ("openai", "length"),
    ("openai", "content_filter"),
    ("openai", None),
]
UNFINISHED_CASES = [
    pytest.param(name, reason, answer, id=f"{name}-{reason}-{case}")
    for case, answer, reasons in [
        ("cut", CUT_ANSWER, [*STOP.items(), *NOT_STOP]),
        # Complete JSON is not enough: the model has to say that it finished.
        ("complete", FIVE_BLOCKS, NOT_STOP),
    ]
    for name, reason in reasons
]


class FakeProvider(ThreadingHTTPServer):
    """Answers every request with `reply`: an HTTP status, a message content, "close" or "silent".

    A message content comes with the finish reason of the provider that is asked. None leaves it out.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakeProviderHandler)
        self.reply: int | str | list[dict[str, str]] = 500
        self.headers: dict[str, str] = {}
        self.finish_reasons: dict[str, str | None] = dict(STOP)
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
            choice = {"index": 0, "finish_reason": self.server.finish_reasons["openai"], "message": message}
            status, body = 200, {"choices": [choice]}
        else:
            candidate: dict[str, object] = {"content": {"role": "model", "parts": [{"text": reply}]}}
            if (reason := self.server.finish_reasons["google"]) is not None:
                candidate["finishReason"] = reason
            status, body = 200, {"candidates": [candidate]}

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


def service_with_real_client(monkeypatch, name, client_timeout=30):
    monkeypatch.setattr(settings, "MODEL_TIMEOUT_SECONDS", client_timeout)
    return VisionExtractorService(model_name=MODELS[name])


@pytest.mark.parametrize("timeout", [0.0009, 0, -1])
def test_model_timeout_must_be_at_least_one_millisecond(timeout):
    with pytest.raises(ValidationError, match="MODEL_TIMEOUT_SECONDS"):
        Settings(MODEL_TIMEOUT_SECONDS=timeout)


@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize(("attempt", "expected"), [(15, 15), (90, 60)])
def test_client_timeout(provider, monkeypatch, name, attempt, expected):
    client = service_with_real_client(monkeypatch, name, attempt)._get_llm()
    assert (client.timeout if name == "google" else client.request_timeout) == expected


async def extract_with_real_client(monkeypatch, name, client_timeout=30, max_attempts=4):
    service = service_with_real_client(monkeypatch, name, client_timeout)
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


@pytest.mark.parametrize(("name", "finish_reason", "answer"), UNFINISHED_CASES)
async def test_unfinished_answer_is_an_error(provider, sleep, monkeypatch, name, finish_reason, answer):
    provider.reply = answer
    provider.finish_reasons[name] = finish_reason

    error = await extract_with_real_client(monkeypatch, name)

    assert provider.requests == 1
    assert sleep.await_count == 0
    assert_no_provider_text(error)


@pytest.mark.parametrize(
    ("name", "reply"),
    [
        ("google", FIVE_BLOCKS),
        ("google", f"```json\n{FIVE_BLOCKS}\n```"),
        ("google", FIVE_BLOCKS.replace("paragraph 1", "paragraph\n1")),
        ("openai", FIVE_BLOCKS),
    ],
    ids=["google", "google-code_fence", "google-line_break_in_a_string", "openai"],
)
async def test_finished_answer_returns_all_its_blocks(provider, monkeypatch, name, reply):
    provider.reply = reply
    service = service_with_real_client(monkeypatch, name)

    page = await service.aextract_page("data:image/jpeg;base64,dGVzdA==", 1, 1)

    assert [block.reading_order_index for block in page.blocks] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("reply", [429, 500, 503, "close", "silent"])
@pytest.mark.parametrize("name", MODELS)
async def test_transient_error_is_retried_only_by_the_service(provider, sleep, monkeypatch, name, reply):
    provider.reply = reply

    if reply == "silent":
        async with asyncio.timeout(10):
            error = await extract_with_real_client(monkeypatch, name, client_timeout=0.5)
    else:
        error = await extract_with_real_client(monkeypatch, name)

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
    pytest.param(name, reply, STOP[name], status_code, id=f"{name}-{case}")
    for name in MODELS
    for case, reply, status_code in [
        ("success", VALID_OUTPUT, 200),
        ("permanent_error", 400, 502),
        ("invalid_output", INVALID_OUTPUT, 502),
        ("exhausted_retries", 503, 502),
    ]
]
LOG_CASES.append(pytest.param("openai", CONTENT_AS_PARTS, "stop", 502, id="openai-content_as_parts"))
LOG_CASES.extend(
    pytest.param(name, CUT_ANSWER, reason, 502, id=f"{name}-unfinished_answer")
    for name, reason in [("google", "MAX_TOKENS"), ("openai", "length")]
)


@pytest.mark.parametrize(("name", "reply", "finish_reason", "status_code"), LOG_CASES)
def test_logs_never_include_document_content(
    provider, sleep, monkeypatch, capsys, recwarn, restore_logging, name, reply, finish_reason, status_code
):
    provider.reply = reply
    provider.finish_reasons[name] = finish_reason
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
    assert [line for line in logs.splitlines() if MARK in line] == []
    assert not [warning for warning in recwarn if MARK in str(warning.message)]
