"""Shared daily document counters for a single host."""

import hashlib
import hmac
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from math import ceil
from threading import Event, Lock
from time import monotonic, sleep

from docustruct.core.config import settings

_init_lock = Lock()


class QuotaUnavailableError(Exception):
    """The daily counter could not be recorded."""


def _initialize(db: sqlite3.Connection) -> None:
    with _init_lock:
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


def reserve_document(client_ip: str, cancelled: Event | None = None) -> int:
    """Reserve one attempt or return the seconds until midnight UTC."""
    with suppress(ValueError):
        client_ip = str(ip_address(client_ip))
    path = settings.DAILY_QUOTA_DB.absolute()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA busy_timeout=5000")
            _initialize(db)
            db.execute("BEGIN IMMEDIATE")
            if cancelled is not None and cancelled.is_set():
                raise QuotaUnavailableError
            now = datetime.now(UTC)
            day = now.date().isoformat()
            message = f"{day}:{client_ip}".encode()
            secret = settings.QUOTA_HASH_SECRET.get_secret_value().encode()
            visitor = hmac.digest(secret, message, "sha256") if secret else hashlib.sha256(message).digest()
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
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            return ceil((midnight - now).total_seconds())
    except (OSError, sqlite3.Error) as exc:
        raise QuotaUnavailableError from exc
