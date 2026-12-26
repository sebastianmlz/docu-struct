"""Shared daily document counters for a single host."""

import hashlib
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from math import ceil

from docustruct.core.config import settings


class QuotaUnavailableError(Exception):
    """The daily counter could not be recorded."""


def reserve_document(client_ip: str) -> int:
    """Reserve one attempt or return the seconds until midnight UTC."""
    with suppress(ValueError):
        client_ip = str(ip_address(client_ip))
    path = settings.DAILY_QUOTA_DB.absolute()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            day = now.date().isoformat()
            visitor = hashlib.sha256(f"{day}:{client_ip}".encode()).digest()
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage (day TEXT, visitor BLOB, attempts INTEGER, PRIMARY KEY(day, visitor))"
            )
            db.execute("DELETE FROM usage WHERE day < ?", (day,))
            result = db.execute(
                """
                INSERT INTO usage VALUES (?, ?, 1)
                ON CONFLICT(day, visitor) DO UPDATE SET attempts = attempts + 1 WHERE attempts < ?
                """,
                (day, visitor, settings.DAILY_DOCUMENT_LIMIT),
            )
            if result.rowcount:
                return 0
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            return ceil((midnight - now).total_seconds())
    except (OSError, sqlite3.Error) as exc:
        raise QuotaUnavailableError from exc
