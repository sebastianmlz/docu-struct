"""Security, rate limiting, and resource protection primitives for DocuStruct.

Operates autonomously in-memory without external dependencies (no Redis required),
providing strict file validation, IP rate limiting, and concurrency limits for VPS environments.
"""

import asyncio
import logging
import re
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from os.path import splitext

from fastapi import Request

from docustruct.core.config import settings
from docustruct.core.telemetry import telemetry_registry

logger = logging.getLogger("docustruct.core.security")


class SecurityValidationError(Exception):
    """Base error of the security checks."""


class InvalidPDFMagicBytesError(SecurityValidationError):
    """The file does not have the PDF signature."""


class ServerCapacityExceededError(SecurityValidationError):
    """No processing slot is free, or the server is shutting down."""


def validate_pdf_magic_bytes(pdf_bytes: bytes) -> None:
    """Checks that the file has the PDF signature.

    A PDF starts with '%PDF-' (ISO 32000-1, section 7.5.2). It is searched for in the first 1024 bytes,
    to accept files with other bytes before the header.
    """
    if not pdf_bytes or len(pdf_bytes) < 5:
        raise InvalidPDFMagicBytesError("El archivo está vacío o es demasiado pequeño para ser un PDF válido.")

    header_chunk = pdf_bytes[:1024]
    if b"%PDF-" not in header_chunk:
        raise InvalidPDFMagicBytesError(
            "El archivo cargado no contiene la firma binaria requerida (%PDF-). "
            "Posible archivo ejecutable, HTML o script malicioso camuflado."
        )


def sanitize_filename(raw_filename: str | None) -> str:
    """Reduces an uploaded file name to a safe one, against path traversal and injection.

    Unix and Windows directories are removed. Only ASCII letters, digits, '_', '.' and '-' are kept,
    and whitespace becomes '_'. Shorten the stem first to keep the name within 120 characters.
    """
    if not raw_filename or not raw_filename.strip():
        return "document.pdf"

    # Treat both kinds of path separator alike.
    normalized = raw_filename.replace("\\", "/").rstrip("/")
    base_name = normalized.rsplit("/", 1)[-1] if normalized else ""

    clean_name = re.sub(r"[^\w\.\-\s]", "_", base_name, flags=re.ASCII)
    clean_name = re.sub(r"\s+", "_", clean_name).strip("._")

    max_length = 120
    if len(clean_name) > max_length:
        stem, extension = splitext(clean_name)
        extension = extension[: max_length - 1]
        clean_name = stem[: max_length - len(extension)] + extension

    return clean_name or "document.pdf"


def get_client_ip(request: Request) -> str:
    """Client IP for the rate limit: the connection address, unless CLIENT_IP_HEADER names a header."""
    if settings.CLIENT_IP_HEADER:
        # The nearest proxy adds the last value. The client can write all the others.
        values = ",".join(request.headers.getlist(settings.CLIENT_IP_HEADER))
        client_ip = values.rsplit(",", 1)[-1].strip()
        if client_ip:
            return client_ip
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


class InMemoryRateLimiter:
    """Sliding window rate limiter, thread-safe and in memory.

    It needs no Redis, which suits a single server. Inactive keys are removed from time to time
    so that memory does not grow.
    """

    def __init__(self, cleanup_interval_seconds: int = 300) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, list[float]] = {}
        self._cleanup_interval = cleanup_interval_seconds
        self._last_cleanup = time.monotonic()

    def is_allowed(self, key: str, max_requests: int, window_seconds: int = 60) -> tuple[bool, int]:
        """Counts a request of `key` (an IP) if it is within the limit.

        Returns (allowed, retry_after_seconds).
        """
        now = time.monotonic()

        with self._lock:
            self._maybe_cleanup(now)

            timestamps = self._requests.get(key, [])
            valid_timestamps = [t for t in timestamps if now - t < window_seconds]

            if len(valid_timestamps) >= max_requests:
                oldest = valid_timestamps[0]
                retry_after = max(1, int(window_seconds - (now - oldest)))
                self._requests[key] = valid_timestamps
                telemetry_registry.record_ratelimit_rejection()
                return False, retry_after

            valid_timestamps.append(now)
            self._requests[key] = valid_timestamps
            return True, 0

    def _maybe_cleanup(self, now: float) -> None:
        """Removes the keys with no request in the last 300 seconds."""
        if now - self._last_cleanup < self._cleanup_interval:
            return

        self._last_cleanup = now
        expired_keys = []
        for key, timestamps in self._requests.items():
            if not timestamps or (now - timestamps[-1] > 300):
                expired_keys.append(key)

        for key in expired_keys:
            self._requests.pop(key, None)


rate_limiter = InMemoryRateLimiter()


class ConcurrencyGuard:
    """Limits the documents processed at once (MAX_CONCURRENT_JOBS), to protect the memory of the server.

    On shutdown, `drain` rejects new documents and waits for the running ones.
    """

    def __init__(self, max_slots: int | None = None) -> None:
        self._max_slots = max_slots or settings.MAX_CONCURRENT_JOBS
        self._semaphore: asyncio.Semaphore | None = None
        self._active_count = 0
        self._is_shutting_down = False
        self._lock = asyncio.Lock()

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_slots)
        return self._semaphore

    @asynccontextmanager
    async def acquire_slot(self) -> AsyncIterator[None]:
        """Takes a processing slot without waiting: if none is free or the server is shutting down, it raises."""
        if self._is_shutting_down:
            telemetry_registry.record_concurrency_rejection()
            raise ServerCapacityExceededError(
                "El servidor está en proceso de apagado ordenado. No se aceptan nuevos documentos."
            )

        sem = self._get_semaphore()

        if sem.locked():
            telemetry_registry.record_concurrency_rejection()
            logger.warning(
                "All %d processing slots are taken. Rejecting the document.",
                self._max_slots,
            )
            raise ServerCapacityExceededError(
                f"El servidor ha alcanzado su capacidad máxima simultánea ({self._max_slots} documentos). "
                "Por favor intenta nuevamente en unos segundos para evitar saturación de memoria."
            )

        await sem.acquire()
        async with self._lock:
            self._active_count += 1
            telemetry_registry.set_active_concurrency(self._active_count)
            logger.info("Processing slot taken. Active jobs: %d/%d", self._active_count, self._max_slots)

        try:
            yield
        finally:
            sem.release()
            async with self._lock:
                self._active_count = max(0, self._active_count - 1)
                telemetry_registry.set_active_concurrency(self._active_count)
                logger.info("Processing slot released. Active jobs: %d/%d", self._active_count, self._max_slots)

    async def drain(self, timeout_seconds: float = 15.0) -> bool:
        """Rejects new jobs and waits for the running ones. False if some still run at the timeout."""
        self._is_shutting_down = True
        logger.info("Waiting for the running jobs before shutdown. Timeout: %.1fs", timeout_seconds)
        start = time.time()
        while self._active_count > 0 and (time.time() - start) < timeout_seconds:
            await asyncio.sleep(0.25)

        if self._active_count == 0:
            logger.info("All jobs finished.")
            return True

        logger.warning(
            "Shutdown timeout reached with %d jobs still running.",
            self._active_count,
        )
        return False

    @property
    def active_jobs(self) -> int:
        return self._active_count

    @property
    def is_shutting_down(self) -> bool:
        return self._is_shutting_down


concurrency_guard = ConcurrencyGuard()
