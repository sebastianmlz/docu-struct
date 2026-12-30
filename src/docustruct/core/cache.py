"""In-memory idempotent document cache for DocuStruct.

Provides deterministic SHA-256 keyed caching with strict LRU eviction and TTL expiry,
preventing duplicate vision API invocations and preserving upstream quota.
Operates 100% in memory with zero external dependencies.
"""

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from docustruct.core.config import settings

logger = logging.getLogger("docustruct.core.cache")


class IdempotentDocumentCache:
    """Thread-safe LRU cache with TTL for extracted document representations."""

    def __init__(self, max_entries: int = 50, ttl_seconds: int = 3600, enabled: bool = True) -> None:
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.enabled = enabled
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self._hits: int = 0
        self._misses: int = 0
        self._evictions: int = 0

    @staticmethod
    def compute_cache_key(pdf_bytes: bytes, model_name: str, dpi: int) -> str:
        """Hash the document and the settings used for extraction."""
        pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
        model_name = model_name or settings.OPENAI_MODEL
        provider = settings.get_provider_for_model(model_name)
        base_url = None
        effort = None
        if provider != "google":
            base_url = settings.OPENAI_BASE_URL or None
            if model_name.lower().startswith(("gpt-5", "o1", "o3", "o4")):
                effort = settings.OPENAI_REASONING_EFFORT or None
        config = json.dumps([provider, model_name, dpi, base_url, effort])
        return f"{pdf_sha256}:{hashlib.sha256(config.encode()).hexdigest()}"

    def get(self, key: str) -> Any | None:
        """Return the cached result if it has not expired."""
        if not self.enabled:
            return None

        with self._lock:
            if key not in self._cache:
                self._misses += 1
                return None

            inserted_at, data = self._cache[key]
            if (time.monotonic() - inserted_at) > self.ttl_seconds:
                del self._cache[key]
                self._misses += 1
                self._evictions += 1
                logger.debug("Cache entry expired for key %s", key[:16])
                return None

            self._cache.move_to_end(key)
            self._hits += 1
            logger.info("Cache hit for key %s... (total hits %d)", key[:16], self._hits)
            return data

    def set(self, key: str, value: Any) -> None:
        """Store a result and evict the least recently used entry if full."""
        if not self.enabled:
            return

        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            elif len(self._cache) >= self.max_entries:
                evicted_key, _ = self._cache.popitem(last=False)
                self._evictions += 1
                logger.debug("Cache full. Evicted key %s", evicted_key[:16])

            self._cache[key] = (time.monotonic(), value)
            logger.debug("Cached document with key %s... (size %d)", key[:16], len(self._cache))

    def clear(self) -> None:
        """Clear all entries and reset the counters."""
        with self._lock:
            self._cache.clear()
            self._hits = 0
            self._misses = 0
            self._evictions = 0

    @property
    def stats(self) -> dict[str, Any]:
        """Return cache statistics."""
        with self._lock:
            return {
                "enabled": self.enabled,
                "size": len(self._cache),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "hit_ratio": (
                    round(self._hits / (self._hits + self._misses), 3) if (self._hits + self._misses) > 0 else 0.0
                ),
            }


document_cache = IdempotentDocumentCache(
    max_entries=settings.CACHE_MAX_ENTRIES,
    ttl_seconds=settings.CACHE_TTL_SECONDS,
    enabled=settings.CACHE_ENABLED,
)
