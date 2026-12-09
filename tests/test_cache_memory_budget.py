"""The shared L1 memory budget.

Every L1 cache keeps an entry-count bound, but a count says nothing about
bytes: one entry can be a histogram or a 200 MB frame. `MemoryBudget` is the
byte bound — one limit across all caches, enforced by evicting the globally
least-recently-used entry. These tests pin that contract.
"""

from __future__ import annotations

import threading

import numpy as np
import pandas as pd
import pytest

from cave_data_viewer.api.services import swr
from cave_data_viewer.api.services.swr import (
    ImmutableCache,
    MemoryBudget,
    SwrCache,
    estimate_nbytes,
)

KB = 1024


@pytest.fixture()
def budget(monkeypatch):
    """A private budget, so these tests neither see nor disturb caches that
    other tests (or app fixtures) registered on the process-wide one."""
    b = MemoryBudget()
    monkeypatch.setattr(swr, "memory_budget", b)
    return b


def _blob(kb: int) -> bytes:
    return b"x" * (kb * KB)


# --- size estimation -----------------------------------------------------------


def test_estimate_counts_numpy_and_pandas_buffers():
    arr = np.zeros(100_000, dtype=np.float64)
    assert estimate_nbytes(arr) >= 800_000
    frame = pd.DataFrame({"a": np.arange(50_000), "s": ["label"] * 50_000})
    assert estimate_nbytes(frame) >= frame.memory_usage(deep=True).sum()


def test_estimate_sees_inside_nested_containers():
    # The decoration-lookup shape: {root_id: [record, ...]}.
    lookup = {i: [{"cell_type": "L23-IT", "tag": "x" * 50}] for i in range(200)}
    shallow = estimate_nbytes({})
    assert estimate_nbytes(lookup) > shallow + 200 * 100


def test_estimate_of_a_sampled_container_tracks_the_real_size():
    small = {i: [{"cell_type": "L23-IT", "n": i}] for i in range(200)}  # walked
    big = {i: [{"cell_type": "L23-IT", "n": i}] for i in range(20_000)}  # sampled
    per_row_small = estimate_nbytes(small) / 200
    per_row_big = estimate_nbytes(big) / 20_000
    assert per_row_big == pytest.approx(per_row_small, rel=0.35)


# --- accounting ----------------------------------------------------------------


def test_bytes_follow_set_overwrite_and_clear(budget):
    cache = ImmutableCache(maxsize=8)
    cache.set("a", _blob(10))
    cache.set("b", _blob(20))
    assert cache.stats()["bytes"] >= 30 * KB
    cache.set("a", _blob(1))  # overwrite shrinks
    assert 21 * KB <= cache.stats()["bytes"] < 25 * KB
    cache.clear()
    assert cache.stats()["bytes"] == 0
    assert budget.used_bytes() == 0


def test_count_bound_eviction_releases_bytes(budget):
    cache = ImmutableCache(maxsize=2)
    for key in "abc":
        cache.set(key, _blob(10))
    stats = cache.stats()
    assert stats["entries"] == 2
    assert 20 * KB <= stats["bytes"] < 24 * KB
    assert stats["budget_evictions"] == 0  # that was the count bound, not the budget


def test_hard_ttl_expiry_releases_bytes(budget):
    cache = SwrCache(soft_ttl=1, hard_ttl=5, maxsize=8)
    cache.set_with_timestamp("old", _blob(10), fetched_at=0.0)  # long expired
    assert cache.stats()["bytes"] >= 10 * KB
    assert cache.get("old") is None
    assert cache.stats()["bytes"] == 0


# --- enforcement ---------------------------------------------------------------


def test_unlimited_by_default(budget):
    cache = ImmutableCache(maxsize=64)
    for i in range(20):
        cache.set(i, _blob(100))
    assert cache.stats()["entries"] == 20
    assert budget.evictions == 0


def test_over_budget_evicts_least_recently_used_across_caches(budget):
    budget.limit_bytes = 35 * KB
    first = ImmutableCache(maxsize=64)
    second = SwrCache(soft_ttl=60, hard_ttl=60, maxsize=64)
    first.set("oldest", _blob(10))
    second.set("middle", _blob(10))
    first.set("newest", _blob(10))
    assert budget.evictions == 0

    second.set("push", _blob(10))  # 40 KB > 35 KB: the globally oldest goes

    assert first.get("oldest") is None
    assert second.get("middle") is not None
    assert first.get("newest") is not None
    assert second.get("push") is not None
    assert budget.evictions == 1
    assert first.stats()["budget_evictions"] == 1
    assert budget.used_bytes() <= budget.limit_bytes


def test_a_read_protects_an_entry_from_eviction(budget):
    budget.limit_bytes = 35 * KB
    cache = ImmutableCache(maxsize=64)
    other = ImmutableCache(maxsize=64)
    cache.set("a", _blob(10))
    other.set("b", _blob(10))
    cache.set("c", _blob(10))
    assert cache.get("a") is not None  # "a" is now the most recently used

    other.set("d", _blob(10))

    assert cache.get("a") is not None
    assert other.get("b") is None  # "b" became the oldest


def test_value_larger_than_the_budget_is_still_readable_after_set(budget):
    """Callers may read back what they just set, so an oversized value is
    cached alone rather than dropped — bounded to one such entry."""
    budget.limit_bytes = 20 * KB
    cache = ImmutableCache(maxsize=64)
    cache.set("small", _blob(5))
    cache.set("huge", _blob(100))
    assert cache.get("huge") is not None
    assert cache.get("small") is None
    cache.set("next", _blob(5))  # the oversized entry is evictable now
    assert cache.get("huge") is None
    assert cache.get("next") is not None
    assert budget.used_bytes() <= budget.limit_bytes


def test_lowering_the_limit_trims_immediately(budget):
    cache = ImmutableCache(maxsize=64)
    for i in range(10):
        cache.set(i, _blob(10))
    budget.limit_bytes = 25 * KB
    budget.enforce()
    assert budget.used_bytes() <= 25 * KB
    assert cache.get(9) is not None  # most recent survives
    assert cache.get(0) is None


def test_layered_cache_stats_report_l1_bytes(budget):
    from cave_data_viewer.api.services.swr import LayeredImmutableCache

    cache = LayeredImmutableCache(maxsize=8, l2=None, executor=None)
    cache.set(("ds", 1, "t"), _blob(10))
    assert cache.stats()["bytes"] >= 10 * KB


def test_dead_caches_drop_out_of_the_total(budget):
    cache = ImmutableCache(maxsize=8)
    cache.set("a", _blob(50))
    assert budget.used_bytes() >= 50 * KB
    del cache
    import gc

    gc.collect()
    assert budget.used_bytes() == 0


def test_concurrent_sets_across_caches_stay_within_budget(budget):
    """Many threads writing to several caches at once: no deadlock (budget →
    cache is the only lock order) and the limit holds once they finish."""
    budget.limit_bytes = 200 * KB
    caches = [ImmutableCache(maxsize=256) for _ in range(4)]
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(150):
                cache = caches[(n + i) % len(caches)]
                cache.set((n, i), _blob(4))
                cache.get((n, i - 1))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "deadlock"
    assert errors == []
    assert budget.used_bytes() <= budget.limit_bytes
    assert sum(c.stats()["bytes"] for c in caches) == budget.used_bytes()


# --- wiring --------------------------------------------------------------------


def test_create_app_applies_the_configured_budget(monkeypatch):
    from cave_data_viewer.api import create_app

    monkeypatch.setenv("CDV_CACHE_MEMORY_BUDGET_MB", "300")
    app = create_app()
    try:
        assert swr.memory_budget.limit_bytes == 300 * 1024 * 1024
        body = app.test_client().get("/cave-diver/api/v1/stats").get_json()
        assert body["cache_memory"]["limit_bytes"] == 300 * 1024 * 1024
        assert body["cache_memory"]["used_bytes"] >= 0
    finally:
        monkeypatch.delenv("CDV_CACHE_MEMORY_BUDGET_MB")
        create_app()  # restore the default for later tests
