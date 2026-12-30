"""Daily document limits across clients, routes and workers."""

import asyncio
import hashlib
import hmac
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from multiprocessing import get_context
from threading import Barrier, Event, Lock
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from docustruct.core.cache import document_cache
from docustruct.core.config import Settings, settings
from docustruct.core.quota import QuotaUnavailableError, reserve_document
from docustruct.core.security import concurrency_guard
from docustruct.main import app
from docustruct.services.vision_extractor import VisionExtractorService
from tests.test_api import create_synthetic_pdf
from tests.test_partial_extraction import PROCESS, table_page
from tests.test_stream import STREAM, run_request


@pytest.fixture
def quota(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 1)
    monkeypatch.setattr(settings, "DAILY_QUOTA_DB", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(document_cache, "enabled", False)
    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", "X-Forwarded-For")
    extract = AsyncMock(return_value=table_page(1))
    monkeypatch.setattr(VisionExtractorService, "aextract_page", extract)
    return extract


def test_cancellation_during_insert_rolls_back_reservation(quota, monkeypatch):
    cancelled = Event()
    connect = sqlite3.connect

    def cancel_on_insert(sql):
        if sql.lstrip().startswith("INSERT INTO usage"):
            cancelled.set()

    def traced_connect(path):
        db = connect(path)
        db.set_trace_callback(cancel_on_insert)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    with pytest.raises(QuotaUnavailableError):
        reserve_document("192.0.2.1", cancelled)
    assert cancelled.is_set()
    assert reserve_document("192.0.2.1") == 0


@pytest.mark.parametrize("route,disconnect", [(PROCESS, False), (STREAM, False), (STREAM, True)])
async def test_cancelled_reservation_does_not_charge(quota, monkeypatch, route, disconnect):
    assert reserve_document("192.0.2.1") == 0
    closed = asyncio.Event()
    started = asyncio.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def reserve(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            return reserve_document(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr("docustruct.api.v1.documents.reserve_document", reserve)
    if not disconnect:
        monkeypatch.setattr(settings, "DOCUMENT_TIMEOUT_SECONDS", 0.5)
    send = AsyncMock()
    with closing(sqlite3.connect(settings.DAILY_QUOTA_DB)) as db:
        db.execute("BEGIN IMMEDIATE")
        request = asyncio.create_task(run_request("2.4", closed, send, route))
        try:
            await asyncio.wait_for(started.wait(), 2)
            if disconnect:
                closed.set()
                await asyncio.wait({request}, timeout=0.1)
            else:
                await asyncio.wait_for(request, 2)
                assert any(b"processing_timeout" in call.args[0].get("body", b"") for call in send.await_args_list)
            active = concurrency_guard.active_jobs
        finally:
            db.rollback()
            await request
        await asyncio.wait_for(finished.wait(), 2)
        quota.assert_not_awaited()
        assert db.execute("SELECT SUM(attempts) FROM usage").fetchone() == (1,)
        assert active == 1
        async with asyncio.timeout(2):
            while concurrency_guard.active_jobs:
                await asyncio.sleep(0.01)


@pytest.mark.parametrize("first,second", [(PROCESS, PROCESS + "/stream"), (PROCESS + "/stream", PROCESS)])
def test_shared_daily_limit(quota, first, second):
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    headers = {"X-Forwarded-For": "192.0.2.1"}
    assert TestClient(app).post(first, files=files, headers=headers).status_code == 200
    headers["X-Forwarded-For"] = "192.0.2.2, 192.0.2.1"
    blocked = TestClient(app).post(second, files=files, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 86400
    quota.assert_awaited_once()
    headers["X-Forwarded-For"] = "192.0.2.2"
    assert TestClient(app).post(second, files=files, headers=headers).status_code == 200
    assert quota.await_count == 2
    assert b"192.0.2." not in settings.DAILY_QUOTA_DB.read_bytes()


@pytest.mark.parametrize("secret", [None, "", "synthetic-key"])
def test_daily_visitor_digest(quota, monkeypatch, secret):
    if secret is None:
        monkeypatch.delenv("QUOTA_HASH_SECRET", raising=False)
    else:
        monkeypatch.setenv("QUOTA_HASH_SECRET", secret)
    loaded = Settings(_env_file=None)
    assert loaded.QUOTA_HASH_SECRET.get_secret_value() == (secret or "")
    if secret:
        assert secret not in repr(loaded)
        assert secret not in loaded.model_dump_json()
    monkeypatch.setattr(settings, "QUOTA_HASH_SECRET", loaded.QUOTA_HASH_SECRET)
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        assert reserve_document("2001:0DB8:0:0:0:0:0:1") == 0
        assert reserve_document("2001:db8::1") == 86400

    message = b"2026-01-01:2001:db8::1"
    expected = hmac.digest(secret.encode(), message, "sha256") if secret else hashlib.sha256(message).digest()
    with closing(sqlite3.connect(settings.DAILY_QUOTA_DB)) as db:
        assert db.execute("SELECT visitor FROM usage").fetchall() == [(expected,)]


def test_equivalent_ipv6_addresses_share_quota(quota):
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    headers = {"X-Forwarded-For": "2001:db8::1"}
    assert client.post(PROCESS, files=files, headers=headers).status_code == 200
    headers["X-Forwarded-For"] = "2001:0DB8:0:0:0:0:0:1"
    blocked = client.post(PROCESS + "/stream", files=files, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    quota.assert_awaited_once()


def test_configured_daily_limit(quota, monkeypatch):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 2)
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    assert client.post(PROCESS, files=files).status_code == 200
    assert client.post(PROCESS, files=files).status_code == 200
    blocked = client.post(PROCESS, files=files)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    assert quota.await_count == 2


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_openapi_describes_daily_quota_errors(route):
    responses = app.openapi()["paths"][route]["post"]["responses"]
    assert "daily document limit exceeded" in responses["429"]["description"]
    assert "daily quota storage unavailable" in responses["503"]["description"]


def test_daily_limit_fits_sqlite_integer():
    assert Settings(DAILY_DOCUMENT_LIMIT=2**63 - 1).DAILY_DOCUMENT_LIMIT == 2**63 - 1
    with pytest.raises(ValidationError, match="DAILY_DOCUMENT_LIMIT"):
        Settings(DAILY_DOCUMENT_LIMIT=2**63)


def _reserve_in_worker(path):
    settings.DAILY_QUOTA_DB = path
    settings.DATABASE_URL = SecretStr("")
    settings.DAILY_DOCUMENT_LIMIT = 1
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        return reserve_document("192.0.2.1")


def test_quota_survives_worker_restart(tmp_path):
    for expected in (0, 86400):
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as worker:
            assert worker.submit(_reserve_in_worker, tmp_path / "quota.sqlite3").result() == expected


def test_concurrent_cold_start(quota, monkeypatch):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 5)
    start = Barrier(12)
    traces: list[list[str]] = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        statements: list[str] = []
        traces.append(statements)
        db.set_trace_callback(statements.append)
        return db

    def reserve(_):
        start.wait(timeout=10)
        return reserve_document("192.0.2.1")

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    with ThreadPoolExecutor(max_workers=12) as workers:
        results = list(workers.map(reserve, range(12)))
    assert results.count(0) == 5
    assert all(0 <= result <= 86400 for result in results)
    assert len(traces) == 12
    assert sum(sql.startswith("CREATE TABLE") for trace in traces for sql in trace) == 1
    assert all(any("busy_timeout" in sql for sql in trace) for trace in traces)
    with closing(connect(settings.DAILY_QUOTA_DB)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.parametrize("replace", [False, True])
def test_reinitialize_quota_database_at_same_path(quota, replace):
    path = settings.DAILY_QUOTA_DB
    assert reserve_document("192.0.2.1") == 0
    path.unlink()
    if replace:
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE other (id INTEGER)")

    assert reserve_document("192.0.2.1") == 0
    assert reserve_document("192.0.2.1") > 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_atomic_reservations_and_midnight_reset(quota):
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(reserve_document, ["192.0.2.1"] * 8))
        assert sorted(results) == [0] + [1] * 7
        clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
        assert reserve_document("192.0.2.1") == 0
        clock.now.assert_called_with(UTC)


def test_disabled_quota_creates_no_database(quota, monkeypatch):
    monkeypatch.setattr(settings, "DAILY_DOCUMENT_LIMIT", 0)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    assert TestClient(app).post(PROCESS, files=files).status_code == 200
    quota.assert_awaited_once()
    assert not settings.DAILY_QUOTA_DB.exists()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
@pytest.mark.parametrize("code", ["corrupt_pdf", "empty_pdf", "page_limit_exceeded", "page_too_large"])
def test_invalid_pdf_leaves_quota_unused(quota, monkeypatch, route, code):
    client = TestClient(app)
    with monkeypatch.context() as limits:
        limits.setattr(settings, "MAX_PAGES_PER_DOCUMENT", 1)
        if code == "page_too_large":
            limits.setattr(settings, "MAX_PAGE_DIMENSION_POINTS", 800)
        pages = 2 if code == "page_limit_exceeded" else 1
        pdf = b"%PDF-1.7 damaged" if code == "corrupt_pdf" else create_synthetic_pdf(pages)
        if code == "empty_pdf":
            # PDFium can reject a zero-page file before the converter checks its length.
            document = MagicMock()
            document.return_value.__len__.return_value = 0
            limits.setattr("docustruct.services.pdf_converter.pdfium.PdfDocument", document)
        response = client.post(route, files={"file": ("invalid.pdf", pdf)})
    if route == PROCESS:
        assert response.status_code == 400
        assert response.json()["code"] == code
    else:
        assert response.json()["error"]["code"] == code
    quota.assert_not_awaited()
    assert not settings.DAILY_QUOTA_DB.exists()
    assert client.post(route, files={"file": ("valid.pdf", create_synthetic_pdf())}).status_code == 200
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_missing_credentials_leave_quota_unused(quota, monkeypatch, route):
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    client = TestClient(app)
    with monkeypatch.context() as missing:
        for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            missing.setattr(settings, key, SecretStr(""))
        response = client.post(route, files=files)
    assert response.status_code == 503
    assert response.json()["code"] == "model_not_configured"
    quota.assert_not_awaited()
    assert not settings.DAILY_QUOTA_DB.exists()
    assert client.post(route, files=files).status_code == 200
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_cache_hit_remains_available_after_daily_limit(quota, monkeypatch, route):
    monkeypatch.setattr(document_cache, "enabled", True)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    client = TestClient(app)
    assert client.post(PROCESS, files=files).status_code == 200
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setattr(settings, key, SecretStr(""))
    cached = client.post(route, files=files)
    assert cached.status_code == 200
    assert cached.headers["X-Cache-Status"] == "HIT"
    quota.assert_awaited_once()


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_unavailable_database_blocks_extraction(quota, tmp_path, monkeypatch, route):
    monkeypatch.setattr(settings, "DAILY_QUOTA_DB", tmp_path)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    response = TestClient(app).post(route, files=files)
    assert response.status_code == 503
    assert response.json()["code"] == "quota_unavailable"
    assert response.headers["Retry-After"] == "60"
    quota.assert_not_awaited()


class _FakePostgresStore:
    """In-memory transactional simulator for psycopg 3 quota queries."""

    def __init__(self, *, race_on_create: bool = False):
        self.lock = Lock()
        self.table_exists = False
        self.rows: dict[tuple[str, bytes], int] = {}
        self.connect_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.executed: list[tuple[str, tuple[object, ...] | None]] = []
        self.commits = 0
        self.rollbacks = 0
        self.race_on_create = race_on_create
        self.on_execute: list[object] = []

    def connect(self, *args: object, **kwargs: object) -> "_FakePostgresConnection":
        self.connect_calls.append((args, kwargs))
        return _FakePostgresConnection(self)


class _FakePostgresConnection:
    def __init__(self, store: _FakePostgresStore):
        self._store = store
        self._tx_table_exists = False
        self._tx_rows: dict[tuple[str, bytes], int] = {}
        self._closed = False

    def __enter__(self) -> "_FakePostgresConnection":
        self._store.lock.acquire()
        self._tx_table_exists = self._store.table_exists
        self._tx_rows = dict(self._store.rows)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self._store.table_exists = self._store.table_exists or self._tx_table_exists
                self._store.rows = dict(self._tx_rows)
                self._store.commits += 1
            else:
                self._store.rollbacks += 1
        finally:
            self._closed = True
            self._store.lock.release()

    @contextmanager
    def transaction(self):
        saved_exists = self._tx_table_exists
        saved_rows = dict(self._tx_rows)
        try:
            yield
        except BaseException:
            self._tx_table_exists = saved_exists
            self._tx_rows = saved_rows
            raise

    def cursor(self) -> "_FakePostgresCursor":
        return _FakePostgresCursor(self)


class _FakePostgresCursor:
    def __init__(self, conn: _FakePostgresConnection):
        self._conn = conn
        self.rowcount = -1
        self._result: tuple[object, ...] | None = None

    def __enter__(self) -> "_FakePostgresCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql: str, params: tuple[object, ...] | None = None) -> None:
        normalized = " ".join(sql.split())
        self._conn._store.executed.append((normalized, params))
        self.rowcount = -1
        self._result = None

        if normalized == "SET LOCAL lock_timeout = '5000ms'":
            pass
        elif normalized == "SELECT to_regclass('usage')":
            exists = self._conn._store.table_exists or self._conn._tx_table_exists
            self._result = ("usage",) if exists else (None,)
        elif normalized.startswith("CREATE TABLE IF NOT EXISTS usage"):
            if self._conn._store.race_on_create:
                self._conn._store.race_on_create = False
                self._conn._store.table_exists = True
                self._conn._tx_table_exists = True
                raise psycopg.errors.UniqueViolation("duplicate key value violates unique constraint")
            self._conn._tx_table_exists = True
        elif normalized == "DELETE FROM usage WHERE day < %s":
            assert params is not None and len(params) == 1
            cutoff = str(params[0])
            stale = [key for key in self._conn._tx_rows if key[0] < cutoff]
            for key in stale:
                del self._conn._tx_rows[key]
            self.rowcount = len(stale)
        elif normalized.startswith("INSERT INTO usage (day, visitor, attempts) VALUES (%s, %s, 1)"):
            assert params is not None and len(params) == 3
            day = str(params[0])
            visitor = params[1]
            assert isinstance(visitor, bytes)
            limit = params[2]
            assert isinstance(limit, int)
            key = (day, visitor)
            current = self._conn._tx_rows.get(key)
            if current is None:
                self._conn._tx_rows[key] = 1
                self.rowcount = 1
            elif current < limit:
                self._conn._tx_rows[key] = current + 1
                self.rowcount = 1
            else:
                self.rowcount = 0
        else:
            raise AssertionError(f"Unexpected SQL: {normalized}")

        for callback in self._conn._store.on_execute:
            assert callable(callback)
            callback(normalized)

    def fetchone(self) -> tuple[object, ...] | None:
        return self._result


_SYNTHETIC_PG_URL = "postgresql://user:synthetic-secret@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"


@pytest.fixture
def pg_quota(quota, monkeypatch):
    store = _FakePostgresStore()
    monkeypatch.setattr(settings, "DATABASE_URL", SecretStr(_SYNTHETIC_PG_URL))
    monkeypatch.setattr(psycopg, "connect", store.connect)
    return store


def test_postgres_connection_options_and_sql(pg_quota):
    assert reserve_document("192.0.2.1") == 0
    assert reserve_document("192.0.2.1") > 0

    assert not settings.DAILY_QUOTA_DB.exists()
    assert len(pg_quota.connect_calls) == 2
    for args, kwargs in pg_quota.connect_calls:
        assert args == (_SYNTHETIC_PG_URL,)
        assert kwargs == {"connect_timeout": 5, "prepare_threshold": None}
        assert "options" not in kwargs

    sql_statements = [sql for sql, _ in pg_quota.executed]
    assert sql_statements.count("SET LOCAL lock_timeout = '5000ms'") == 2
    assert sum(sql.startswith("CREATE TABLE IF NOT EXISTS usage") for sql in sql_statements) == 1
    assert any("ON CONFLICT (day, visitor) DO UPDATE" in sql for sql in sql_statements)
    assert pg_quota.commits == 2
    assert pg_quota.rollbacks == 0


def test_postgres_atomic_reservations_and_utc_rollover(pg_quota):
    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(reserve_document, ["192.0.2.1"] * 8))
        assert sorted(results) == [0] + [1] * 7
        assert len(pg_quota.rows) == 1

        clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
        assert reserve_document("192.0.2.1") == 0
        assert all(day == "2026-01-02" for day, _ in pg_quota.rows)
        clock.now.assert_called_with(UTC)


@pytest.mark.parametrize("secret", [None, "", "synthetic-key"])
def test_postgres_visitor_digest_and_ip_normalization(pg_quota, monkeypatch, secret):
    if secret is None:
        monkeypatch.delenv("QUOTA_HASH_SECRET", raising=False)
    else:
        monkeypatch.setenv("QUOTA_HASH_SECRET", secret)
    loaded = Settings(_env_file=None)
    monkeypatch.setattr(settings, "QUOTA_HASH_SECRET", loaded.QUOTA_HASH_SECRET)

    with patch("docustruct.core.quota.datetime") as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        assert reserve_document("2001:0DB8:0:0:0:0:0:1") == 0
        assert reserve_document("2001:db8::1") == 86400

    message = b"2026-01-01:2001:db8::1"
    expected = hmac.digest(secret.encode(), message, "sha256") if secret else hashlib.sha256(message).digest()
    assert list(pg_quota.rows.keys()) == [("2026-01-01", expected)]


def test_postgres_concurrent_table_creation_race(quota, monkeypatch):
    store = _FakePostgresStore(race_on_create=True)
    monkeypatch.setattr(settings, "DATABASE_URL", SecretStr(_SYNTHETIC_PG_URL))
    monkeypatch.setattr(psycopg, "connect", store.connect)

    assert reserve_document("192.0.2.1") == 0
    assert store.table_exists is True
    assert store.commits == 1
    assert store.rollbacks == 0


def test_postgres_cancellation_before_connect(pg_quota):
    cancelled = Event()
    cancelled.set()
    with pytest.raises(QuotaUnavailableError):
        reserve_document("192.0.2.1", cancelled)
    assert pg_quota.connect_calls == []


def test_postgres_cancellation_during_insert_rolls_back(pg_quota):
    cancelled = Event()

    def cancel_on_insert(sql: str) -> None:
        if sql.startswith("INSERT INTO usage"):
            cancelled.set()

    pg_quota.on_execute.append(cancel_on_insert)
    with pytest.raises(QuotaUnavailableError):
        reserve_document("192.0.2.1", cancelled)

    assert cancelled.is_set()
    assert pg_quota.rollbacks == 1
    assert pg_quota.commits == 0
    assert pg_quota.rows == {}

    pg_quota.on_execute.clear()
    assert reserve_document("192.0.2.1") == 0
    assert pg_quota.commits == 1


@pytest.mark.parametrize(
    "error",
    [
        psycopg.OperationalError(f"could not connect to {_SYNTHETIC_PG_URL}"),
        OSError(f"network unreachable for {_SYNTHETIC_PG_URL}"),
        ValueError(f"invalid URI {_SYNTHETIC_PG_URL}"),
    ],
)
def test_postgres_errors_hide_database_url(quota, monkeypatch, error):
    monkeypatch.setattr(settings, "DATABASE_URL", SecretStr(_SYNTHETIC_PG_URL))
    monkeypatch.setattr(psycopg, "connect", MagicMock(side_effect=error))

    with pytest.raises(QuotaUnavailableError) as exc_info:
        reserve_document("192.0.2.1")

    assert exc_info.value.__cause__ is None
    assert "synthetic-secret" not in str(exc_info.value)


@pytest.mark.parametrize("route", [PROCESS, PROCESS + "/stream"])
def test_postgres_api_quota_429_and_503(quota, pg_quota, monkeypatch, route):
    client = TestClient(app)
    files = {"file": ("test.pdf", create_synthetic_pdf(1), "application/pdf")}
    headers = {"X-Forwarded-For": "192.0.2.1"}

    assert client.post(route, files=files, headers=headers).status_code == 200
    blocked = client.post(route, files=files, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "daily_limit_exceeded"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 86400
    quota.assert_awaited_once()

    monkeypatch.setattr(psycopg, "connect", MagicMock(side_effect=psycopg.OperationalError("connection refused")))
    unavailable = client.post(route, files=files, headers={"X-Forwarded-For": "192.0.2.2"})
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] == "quota_unavailable"
    assert unavailable.headers["Retry-After"] == "60"
    quota.assert_awaited_once()


def test_whitespace_database_url_falls_back_to_sqlite(quota, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", SecretStr("   "))
    assert reserve_document("192.0.2.1") == 0
    assert settings.DAILY_QUOTA_DB.exists()
