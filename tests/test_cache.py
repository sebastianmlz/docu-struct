"""Unit tests for the in-memory idempotent LRU document cache."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from docustruct.core.cache import IdempotentDocumentCache
from docustruct.core.config import settings


def test_cache_ttl_ignores_wall_clock_changes():
    cache = IdempotentDocumentCache(ttl_seconds=10)
    with patch("docustruct.core.cache.time") as clock:
        clock.time.return_value = 100
        clock.monotonic.return_value = 20
        cache.set("key", "data")
        clock.time.return_value = 200
        clock.monotonic.return_value = 25
        assert cache.get("key") == "data"
        clock.time.return_value = 50
        clock.monotonic.return_value = 31
        assert cache.get("key") is None


@pytest.mark.parametrize("reasoning_model", ["gpt-5", "o1-mini", "o3-mini", "o4-mini"])
def test_cache_key_uses_effective_settings(monkeypatch, reasoning_model: str):
    def key(model: str) -> str:
        return IdempotentDocumentCache.compute_cache_key(b"pdf", model, 150)

    monkeypatch.setattr(settings, "OPENAI_REASONING_EFFORT", "low")
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    gemini = key("gemini-flash")
    standard = key("gpt-4o")
    reasoning = key(reasoning_model)
    monkeypatch.setattr(settings, "OPENAI_REASONING_EFFORT", "high")
    assert key(reasoning_model) != reasoning
    assert key("gpt-4o") == standard
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://example.org/v1?token=private")
    assert key("gpt-4o") != standard
    assert "private" not in key("gpt-4o")
    assert key("gemini-flash") == gemini


def test_cache_key_distinguishes_providers(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "google")
    key = IdempotentDocumentCache.compute_cache_key
    google = key(b"pdf", "custom", 150)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    assert key(b"pdf", "custom", 150) != google


def test_cache_key_uses_openai_url_for_unknown_provider(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "unknown")
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    key = IdempotentDocumentCache.compute_cache_key
    default = key(b"pdf", "custom", 150)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://example.org/v1")
    assert key(b"pdf", "custom", 150) != default


def test_cache_key_preserves_exact_model_name(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_REASONING_EFFORT", "low")
    key = IdempotentDocumentCache.compute_cache_key
    padded = key(b"pdf", " gpt-5", 150)
    assert padded != key(b"pdf", "gpt-5", 150)
    assert key(b"pdf", "GPT-5", 150) != key(b"pdf", "gpt-5", 150)
    monkeypatch.setattr(settings, "OPENAI_REASONING_EFFORT", "high")
    assert key(b"pdf", " gpt-5", 150) == padded


def test_cache_insert_and_retrieve_hit():
    """Check cache misses and hits."""
    cache = IdempotentDocumentCache(max_entries=10, ttl_seconds=60)
    pdf_sample = b"%PDF-1.4 test document content"

    key = cache.compute_cache_key(pdf_sample, "gemini-3.8-flash", 150)
    assert cache.get(key) is None
    assert cache.stats["misses"] == 1
    assert cache.stats["hits"] == 0

    mock_result = {"status": "success", "tables": 2}
    cache.set(key, mock_result)

    retrieved = cache.get(key)
    assert retrieved == mock_result
    assert cache.stats["hits"] == 1
    assert cache.stats["size"] == 1


def test_cache_lru_eviction():
    """Evict the least recently used entry when full."""
    cache = IdempotentDocumentCache(max_entries=3, ttl_seconds=300)

    cache.set("key_A", "doc_A")
    cache.set("key_B", "doc_B")
    cache.set("key_C", "doc_C")
    assert cache.stats["size"] == 3

    assert cache.get("key_A") == "doc_A"

    cache.set("key_D", "doc_D")
    assert cache.stats["size"] == 3
    assert cache.stats["evictions"] == 1

    assert cache.get("key_B") is None
    assert cache.get("key_A") == "doc_A"
    assert cache.get("key_C") == "doc_C"
    assert cache.get("key_D") == "doc_D"


def test_cache_ttl_expiration():
    """Discard expired entries."""
    cache = IdempotentDocumentCache(max_entries=5, ttl_seconds=1)
    cache.set("key_exp", "expiring_doc")

    assert cache.get("key_exp") == "expiring_doc"

    inserted_at, data = cache._cache["key_exp"]
    cache._cache["key_exp"] = (inserted_at - 10.0, data)

    assert cache.get("key_exp") is None
    assert cache.stats["evictions"] == 1
    assert cache.stats["size"] == 0


def test_cache_disabled_behavior():
    """A disabled cache stores and returns nothing."""
    cache = IdempotentDocumentCache(max_entries=5, ttl_seconds=60, enabled=False)
    cache.set("key_dis", "data")
    assert cache.get("key_dis") is None
    assert cache.stats["size"] == 0


def test_cache_concurrent_thread_safety():
    """Check concurrent reads and writes."""
    cache = IdempotentDocumentCache(max_entries=20, ttl_seconds=300)

    def worker(worker_id: int):
        for i in range(25):
            k = f"key_{worker_id}_{i % 5}"
            cache.set(k, f"val_{worker_id}_{i}")
            _ = cache.get(k)

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(worker, idx) for idx in range(6)]
        for f in futures:
            f.result()

    assert cache.stats["size"] <= 20
    assert cache.stats["hits"] > 0
