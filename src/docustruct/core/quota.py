"""Shared daily document counters backed by SQLite or PostgreSQL."""

import hashlib
import hmac
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from math import ceil
from threading import Event, Lock
from time import monotonic, sleep

import psycopg

from docustruct.core.config import settings

_sqlite_init_lock = Lock()
_pg_init_lock = Lock()

_PG_CREATE_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS usage (day TEXT, visitor BYTEA, attempts BIGINT, PRIMARY KEY (day, visitor))"
)
_PG_UPSERT_SQL = """
INSERT INTO usage (day, visitor, attempts) VALUES (%s, %s, 1)
ON CONFLICT (day, visitor) DO UPDATE SET attempts = usage.attempts + 1 WHERE usage.attempts < %s
"""


class QuotaUnavailableError(Exception):
    """The daily counter could not be recorded."""


def _visitor_digest(day: str, client_ip: str) -> bytes:
    message = f"{day}:{client_ip}".encode()
    secret = settings.QUOTA_HASH_SECRET.get_secret_value().encode()
    return hmac.digest(secret, message, "sha256") if secret else hashlib.sha256(message).digest()


def _seconds_until_midnight(now: datetime) -> int:
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return ceil((midnight - now).total_seconds())


def _initialize_sqlite(db: sqlite3.Connection) -> None:
    with _sqlite_init_lock:
        # Concurrent journal mode changes can return SQLITE_BUSY without waiting for the busy timeout.
        deadline = monotonic() + 5
        while True:
            try:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                    raise
                sleep(0.01)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage'").fetchone():
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage (day TEXT, visitor BLOB, attempts INTEGER, PRIMARY KEY(day, visitor))"
            )


def _initialize_postgres(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    with _pg_init_lock, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('usage')")
        row = cur.fetchone()
        if row is not None and row[0] is not None:
            return
        try:
            with conn.transaction():
                cur.execute(_PG_CREATE_TABLE_SQL)
        except psycopg.errors.UniqueViolation:
            # Another worker created the table concurrently.
            pass


def _reserve_sqlite(client_ip: str, cancelled: Event | None = None) -> int:
    path = settings.DAILY_QUOTA_DB.absolute()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA busy_timeout=5000")
            _initialize_sqlite(db)
            db.execute("BEGIN IMMEDIATE")
            if cancelled is not None and cancelled.is_set():
                raise QuotaUnavailableError
            now = datetime.now(UTC)
            day = now.date().isoformat()
            visitor = _visitor_digest(day, client_ip)
            db.execute("DELETE FROM usage WHERE day < ?", (day,))
            result = db.execute(
                """
                INSERT INTO usage VALUES (?, ?, 1)
                ON CONFLICT(day, visitor) DO UPDATE SET attempts = attempts + 1 WHERE attempts < ?
                """,
                (day, visitor, settings.DAILY_DOCUMENT_LIMIT),
            )
            if cancelled is not None and cancelled.is_set():
                raise QuotaUnavailableError
            if result.rowcount:
                return 0
            return _seconds_until_midnight(now)
    except (OSError, sqlite3.Error) as exc:
        raise QuotaUnavailableError from exc


def _reserve_postgres(database_url: str, client_ip: str, cancelled: Event | None = None) -> int:
    if cancelled is not None and cancelled.is_set():
        raise QuotaUnavailableError
    try:
        with psycopg.connect(database_url, connect_timeout=5, prepare_threshold=None) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5000ms'")
            _initialize_postgres(conn)
            if cancelled is not None and cancelled.is_set():
                raise QuotaUnavailableError
            now = datetime.now(UTC)
            day = now.date().isoformat()
            visitor = _visitor_digest(day, client_ip)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM usage WHERE day < %s", (day,))
                cur.execute(_PG_UPSERT_SQL, (day, visitor, settings.DAILY_DOCUMENT_LIMIT))
                reserved = cur.rowcount > 0
            if cancelled is not None and cancelled.is_set():
                raise QuotaUnavailableError
            if reserved:
                return 0
            return _seconds_until_midnight(now)
    except (OSError, ValueError, psycopg.Error):
        raise QuotaUnavailableError from None


def reserve_document(client_ip: str, cancelled: Event | None = None) -> int:
    """Reserve one attempt or return the seconds until midnight UTC."""
    with suppress(ValueError):
        client_ip = str(ip_address(client_ip))
    database_url = settings.DATABASE_URL.get_secret_value().strip()
    if database_url:
        return _reserve_postgres(database_url, client_ip, cancelled)
    return _reserve_sqlite(client_ip, cancelled)
