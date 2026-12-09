"""Stampede protection for synchronous cold misses.

`RevalidationExecutor` dedups background refreshes; these tests cover the
other half — `get_or_fetch` on the cache classes themselves, which is
what a request-path cold miss goes through. The invariants are: one
`fetch` per key no matter how many threads race, one L2 read and one L2
write for that flight, and a leader failure that reaches every follower
without leaving the key wedged.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from cave_data_viewer.api.services.longlived_registry import LonglivedRegistry
from cave_data_viewer.api.services.swr import (
    ImmutableCache,
    LayeredImmutableCache,
    LayeredSwrCache,
    SingleFlight,
    SwrCache,
)

from .test_layered_swr_cache import FakeExecutor, FakeL2


THREADS = 16


def _race(fn, n: int = THREADS):
    """Run `fn()` on `n` threads released as simultaneously as possible.

    Returns `(results, exceptions)`. A barrier rather than a plain pool
    submit: without it the first thread routinely finishes before the
    last one starts, which is exactly the interleaving the test needs to
    rule out.
    """
    barrier = threading.Barrier(n)
    results: list = []
    errors: list = []
    lock = threading.Lock()

    def _worker():
        barrier.wait(timeout=5)
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 — recorded, asserted on
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(value)

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(lambda _: _worker(), range(n)))
    return results, errors


class CountingFetch:
    """Slow fetch that records how many times it actually ran."""

    def __init__(self, value="payload", *, delay: float = 0.05, exc=None):
        self.value = value
        self.delay = delay
        self.exc = exc
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.value


# ----- SingleFlight primitive ------------------------------------------------


def test_single_flight_runs_fetch_once_across_threads():
    flight = SingleFlight()
    fetch = CountingFetch()
    results, errors = _race(lambda: flight.run("k", fetch))
    assert not errors
    assert fetch.calls == 1
    assert [r[0] for r in results] == ["payload"] * THREADS
    # Exactly one thread was the leader; everyone else waited.
    assert sum(1 for _value, leader in results if leader) == 1
    assert flight.waits == THREADS - 1
    assert flight.in_flight_count() == 0


def test_single_flight_propagates_leader_exception_and_clears_key():
    flight = SingleFlight()
    fetch = CountingFetch(exc=RuntimeError("upstream down"))
    results, errors = _race(lambda: flight.run("k", fetch))
    assert not results
    assert len(errors) == THREADS
    assert all(isinstance(e, RuntimeError) for e in errors)
    assert fetch.calls == 1
    # The failed flight must not wedge the key — a later caller retries.
    assert flight.in_flight_count() == 0
    value, leader = flight.run("k", lambda: "recovered")
    assert (value, leader) == ("recovered", True)


# ----- Cache-level get_or_fetch ----------------------------------------------


@pytest.mark.parametrize(
    "make_cache",
    [
        lambda: SwrCache(soft_ttl=10, hard_ttl=100),
        lambda: ImmutableCache(),
        lambda: LayeredSwrCache(soft_ttl=10, hard_ttl=100, l2=None),
        lambda: LayeredImmutableCache(l2=None),
    ],
    ids=["swr", "immutable", "layered_swr", "layered_immutable"],
)
def test_cold_miss_fetches_once_for_every_cache_family(make_cache):
    cache = make_cache()
    fetch = CountingFetch()
    results, errors = _race(lambda: cache.get_or_fetch("k", fetch))
    assert not errors
    assert fetch.calls == 1
    assert results == ["payload"] * THREADS
    assert cache.get("k")[0] == "payload"
    stats = cache.stats()
    assert stats["single_flight_waits"] == THREADS - 1
    assert stats["sets"] == 1


@pytest.mark.parametrize(
    "make_cache",
    [
        lambda: SwrCache(soft_ttl=10, hard_ttl=100),
        lambda: LayeredSwrCache(soft_ttl=10, hard_ttl=100, l2=None),
    ],
    ids=["swr", "layered_swr"],
)
def test_leader_exception_reaches_all_followers(make_cache):
    cache = make_cache()
    fetch = CountingFetch(exc=ValueError("CAVE 502"))
    results, errors = _race(lambda: cache.get_or_fetch("k", fetch))
    assert not results
    assert len(errors) == THREADS
    assert all(isinstance(e, ValueError) for e in errors)
    assert fetch.calls == 1
    # Nothing cached, and the in-flight entry is gone so the next caller
    # gets a clean retry rather than the previous failure forever.
    assert cache.get("k") is None
    assert cache.get_or_fetch("k", lambda: "second try") == "second try"


def test_l2_is_read_once_and_written_once_under_a_stampede():
    """The leader owns the L2 round-trip. Followers must not each issue
    their own GCS read — that is the whole point of running the slow
    lookup inside the leader path."""
    l2 = FakeL2()
    executor = FakeExecutor()
    cache = LayeredImmutableCache(l2=l2, executor=executor)
    fetch = CountingFetch()

    results, errors = _race(lambda: cache.get_or_fetch("k", fetch))
    assert not errors
    assert results == ["payload"] * THREADS
    assert fetch.calls == 1
    assert l2.get_calls == ["k"], "followers must not re-read L2"
    assert len(l2.set_calls) == 1, "one flight, one L2 write"
    assert len(executor.submissions) == 1


def test_l2_hit_short_circuits_the_fetch_for_the_whole_stampede():
    l2 = FakeL2()
    l2.store["k"] = ("from-gcs", time.time() - 1)
    cache = LayeredImmutableCache(l2=l2)
    fetch = CountingFetch()

    results, errors = _race(lambda: cache.get_or_fetch("k", fetch))
    assert not errors
    assert results == ["from-gcs"] * THREADS
    assert fetch.calls == 0
    assert l2.get_calls == ["k"]
    assert cache.stats()["hits_l2"] == 1


def test_warm_key_never_enters_the_flight():
    cache = ImmutableCache()
    cache.set("k", "warm")
    fetch = CountingFetch()
    assert cache.get_or_fetch("k", fetch) == "warm"
    assert fetch.calls == 0
    assert cache.stats()["single_flight_waits"] == 0


def test_get_or_fetch_with_layer_attributes_the_source():
    l2 = FakeL2()
    cache = LayeredImmutableCache(l2=l2)
    assert cache.get_or_fetch_with_layer("k", lambda: "v") == ("v", "fetch")
    assert cache.get_or_fetch_with_layer("k", lambda: "v2") == ("v", "l1")

    cache.clear()
    # Still in L2 — the leader promotes rather than refetching.
    assert cache.get_or_fetch_with_layer("k", lambda: "v3") == ("v", "l2")


def test_follower_timeout_does_not_hang_forever():
    cache = ImmutableCache()
    release = threading.Event()
    started = threading.Event()

    def _slow():
        started.set()
        release.wait(timeout=5)
        return "eventually"

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(cache.get_or_fetch, "k", _slow)
        assert started.wait(timeout=2)
        follower = pool.submit(
            cache.get_or_fetch, "k", lambda: "unused", timeout=0.05
        )
        with pytest.raises(Exception):
            follower.result(timeout=2)
        release.set()
        assert leader.result(timeout=2) == "eventually"


# ----- LonglivedRegistry uses the same primitive -----------------------------


class _CountingInfoStore:
    def __init__(self) -> None:
        self.calls = 0
        self._lock = threading.Lock()

    def get_json(self, filename: str):
        with self._lock:
            self.calls += 1
        time.sleep(0.05)
        return {"longlived_versions": [1, 2]}


def test_longlived_registry_fetches_marker_once_under_a_stampede():
    store = _CountingInfoStore()
    registry = LonglivedRegistry(store, ttl_seconds=300)
    results, errors = _race(lambda: registry.longlived_set("ds"))
    assert not errors
    assert results == [{1, 2}] * THREADS
    assert store.calls == 1
