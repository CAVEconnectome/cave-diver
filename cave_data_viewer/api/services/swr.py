"""SWR (stale-while-revalidate) and immutable cache primitives.

Two families of cache:

- :class:`SwrCache` / :class:`LayeredSwrCache` — mutable, TTL-gated.
  Suitable for data that changes over time but for which serving slightly
  stale is acceptable while a background revalidation refreshes.

- :class:`ImmutableCache` / :class:`LayeredImmutableCache` — immutable
  by-key. Suitable for data whose key pins enough invariants that any
  hit is bit-identical to a fresh fetch (e.g. ``(ds, mat_version,
  table)`` for materialized snapshots, or ``(ds, ft_id, parquet_uri)``
  for parquet-pinned embedding frames). No soft/hard TTL gating; hits
  always read "fresh"; bucket lifecycle on the L2 layer is the single
  source of L2 expiry.

The L1 storage shape (an ``LRUCache`` keyed by tuple → ``(value,
fetched_at)``) is shared via :class:`_BaseCacheStorage`. The two
families implement their own read-time semantics on top.

The Layered variants compose: ``LayeredSwrCache`` wraps an internal
``SwrCache`` as its L1; ``LayeredImmutableCache`` wraps an internal
``ImmutableCache`` as its L1. Both inherit the L1+L2 read/write fan-out
from :class:`_BaseLayeredCache` and differ only in (a) what TTL gate
applies to L2 entries and (b) which L1 type they instantiate.

The deprecated ``immutable=True`` constructor flag on the old
``SwrCache`` / ``LayeredSwrCache`` raises ``TypeError`` — use the
sibling immutable classes instead.

Single-flight
-------------
``RevalidationExecutor`` dedups *background* refreshes. Synchronous cold
misses had no such protection: N concurrent requests for the same
uncached key each ran the full upstream fetch. Every cache class here
exposes :meth:`get_or_fetch`, which elects one leader per key to run the
fetch (outside the cache lock) while the rest wait on its result — so a
cold key costs one upstream query, one L2 read and one L2 write no
matter how many requests land on it at once.

Statistics
----------
Every cache exposes :meth:`stats` with a uniform key set (``entries``,
``maxsize``, ``hits_l1``, ``hits_l2``, ``misses``, ``sets``,
``l2_writes``, ``l2_write_drops``, ``single_flight_waits``). L1-only
caches report zeros for the L2 fields. Counters are plain ints bumped
under the lock the read/write already takes — no new hot-path locking.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

from cachetools import LRUCache


logger = logging.getLogger("cdv.cache")


_DEPRECATED_IMMUTABLE_FLAG = (
    "{cls_name} no longer accepts immutable=True — use {immutable_name} "
    "for immutable-data semantics. See cave_data_viewer/api/services/swr.py."
)


# ============================================================================
# Single-flight
# ============================================================================


class SingleFlight:
    """Per-key leader/follower dedup for synchronous work.

    ``run(key, fetch)`` returns ``(value, was_leader)``. The first caller
    for a key becomes the leader and runs ``fetch()`` with no lock held;
    concurrent callers for the same key block on the leader's future and
    receive the same value — or the same exception. The in-flight entry
    is cleared before the result is published, so the next caller after
    completion starts a fresh flight (and, in cache use, finds the value
    already stored).

    Standalone (rather than baked into the cache classes) because
    non-``swr`` caches need it too — see
    ``services/longlived_registry.py``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[Any, Future] = {}
        self._waits = 0

    @property
    def waits(self) -> int:
        """How many callers have waited on someone else's flight."""
        with self._lock:
            return self._waits

    def in_flight_count(self) -> int:
        with self._lock:
            return len(self._inflight)

    def run(
        self,
        key: Any,
        fetch: Callable[[], Any],
        *,
        timeout: float | None = None,
    ) -> tuple[Any, bool]:
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None:
                self._waits += 1
                future = existing
                leader = False
            else:
                future = Future()
                self._inflight[key] = future
                leader = True

        if not leader:
            # Followers inherit the leader's outcome, including its
            # exception — a failed cold fetch must not look like a
            # success to everyone who piled on behind it.
            return future.result(timeout=timeout), False

        try:
            value = fetch()
        except BaseException as exc:  # noqa: BLE001 — re-raised below
            self._finish(key)
            future.set_exception(exc)
            raise
        self._finish(key)
        future.set_result(value)
        return value, True

    def _finish(self, key: Any) -> None:
        with self._lock:
            self._inflight.pop(key, None)


class _SingleFlightCacheMixin:
    """``get_or_fetch`` for both cache families.

    Subclasses supply two hooks:

    - ``_sf_fast_get(key)`` — the cheap, per-caller lookup (L1 only).
    - ``_sf_slow_get(key)`` — the leader-only lookup, which for a layered
      cache includes the GCS L2 round-trip. Running L2 in the leader is
      the point: 16 cold callers would otherwise issue 16 GCS reads for
      the same object.

    Both return ``(value, layer)`` or ``None``.
    """

    _single_flight: SingleFlight

    def _sf_fast_get(self, key: Any) -> tuple[Any, str] | None:
        raise NotImplementedError

    def _sf_slow_get(self, key: Any) -> tuple[Any, str] | None:
        raise NotImplementedError

    def _sf_note_wait(self) -> None:
        """Hook so each class can bump its own ``single_flight_waits``."""

    def get_or_fetch(
        self,
        key: Any,
        fetch: Callable[[], Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """Return the cached value for `key`, computing it at most once
        across concurrent callers.

        `fetch` runs outside every cache lock. The leader stores the
        result through the normal :meth:`set` path, so an L2
        write-through happens exactly once. `timeout` bounds only the
        *follower* wait (the leader is bounded by whatever `fetch` does).
        """
        return self.get_or_fetch_with_layer(key, fetch, timeout=timeout)[0]

    def get_or_fetch_with_layer(
        self,
        key: Any,
        fetch: Callable[[], Any],
        *,
        timeout: float | None = None,
    ) -> tuple[Any, str]:
        """:meth:`get_or_fetch` plus where the value came from:

        - ``"l1"`` — in-process hit, no coordination needed.
        - ``"l2"`` — leader promoted it from the object store.
        - ``"fetch"`` — leader ran `fetch`.
        - ``"wait"`` — follower took another caller's result.

        Callers that record per-stage timings use this to attribute
        latency the way ``get_with_layer`` does on a plain read.
        """
        hit = self._sf_fast_get(key)
        if hit is not None:
            return hit

        holder: dict[str, str] = {}

        def _lead() -> Any:
            # Re-check under leadership: a flight that finished between
            # our fast read and our becoming leader has already stored
            # the value, and an L2 hit beats a fresh upstream query.
            slow = self._sf_slow_get(key)
            if slow is not None:
                holder["layer"] = slow[1]
                return slow[0]
            value = fetch()
            holder["layer"] = "fetch"
            try:
                self.set(key, value)
            except Exception as exc:  # pragma: no cover — defensive
                # A cache write must never fail the request that produced
                # a perfectly good value.
                logger.warning(
                    "cache_set_failed key=%r: %s: %s",
                    key, type(exc).__name__, exc,
                )
            return value

        value, was_leader = self._single_flight.run(key, _lead, timeout=timeout)
        if not was_leader:
            self._sf_note_wait()
            return value, "wait"
        return value, holder.get("layer", "fetch")


# ============================================================================
# Shared L1 storage
# ============================================================================


class _BaseCacheStorage(_SingleFlightCacheMixin):
    """Shared L1 storage for :class:`SwrCache` and :class:`ImmutableCache`.

    Owns the ``LRUCache`` + lock and the write paths (``set`` /
    ``set_with_timestamp``) plus simple membership / clear semantics.
    Read-time methods (``get`` and friends) live on the concrete
    subclasses because their TTL semantics differ.
    """

    def __init__(self, *, maxsize: int):
        self._cache: LRUCache = LRUCache(maxsize=maxsize)
        self._lock = threading.Lock()
        self._single_flight = SingleFlight()
        # Counters live under `_lock`, which every read/write already
        # takes — no extra synchronization on the hot path.
        self._hits = 0
        self._misses = 0
        self._sets = 0
        self._sf_waits = 0

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            self._cache[key] = (value, time.time())
            self._sets += 1

    def set_with_timestamp(self, key: Any, value: Any, fetched_at: float) -> None:
        """Set with an explicit `fetched_at`. Used to promote an L2 entry
        to L1 without resetting freshness — a 3-hour-old L2 snapshot
        must appear 3-hours-old on the new pod (potentially stale →
        schedules revalidation for SwrCache; informational only for
        ImmutableCache), not freshly minted.
        """
        with self._lock:
            self._cache[key] = (value, fetched_at)
            self._sets += 1

    def __contains__(self, key: Any) -> bool:
        # Defers to the subclass's `get` so the TTL gate (SwrCache) or
        # always-fresh shortcut (ImmutableCache) applies correctly.
        return self.get(key) is not None  # type: ignore[attr-defined]

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict[str, int]:
        """Snapshot of this cache's counters. ``hits_l2`` / ``l2_writes``
        / ``l2_write_drops`` are structurally zero here — an L1-only
        cache has no second layer — but the key set stays uniform so a
        stats endpoint can render every cache with one shape."""
        with self._lock:
            return {
                "entries": len(self._cache),
                "maxsize": self._cache.maxsize,
                "hits_l1": self._hits,
                "hits_l2": 0,
                "misses": self._misses,
                "sets": self._sets,
                "l2_writes": 0,
                "l2_write_drops": 0,
                "single_flight_waits": self._sf_waits,
            }

    # -- single-flight hooks ---------------------------------------------

    def _sf_fast_get(self, key: Any) -> tuple[Any, str] | None:
        result = self.get(key)  # type: ignore[attr-defined]
        return (result[0], "l1") if result is not None else None

    def _sf_slow_get(self, key: Any) -> tuple[Any, str] | None:
        # No L2 here; the leader re-checks L1 to catch a flight that
        # completed between our fast read and our becoming leader. The
        # re-check is uncounted — it is bookkeeping inside one logical
        # lookup, and counting it would report two misses for every cold
        # key.
        result = self._read(key, count=False)  # type: ignore[attr-defined]
        return (result[0], "l1") if result is not None else None

    def _sf_note_wait(self) -> None:
        with self._lock:
            self._sf_waits += 1


# ============================================================================
# Mutable, TTL-gated caches
# ============================================================================


class SwrCache(_BaseCacheStorage):
    """Stale-while-revalidate cache.

    `get(key)` returns ``(value, "fresh"|"stale")`` if the entry is
    within hard TTL, ``None`` if absent or past hard TTL. Stale hits are
    the caller's signal to queue a background revalidation; the cached
    value is still served immediately.

    L1-only — values are stored as live Python objects, no serialization
    overhead. The L2 layer (when present, via :class:`LayeredSwrCache`)
    does its own serialization round-trip (parquet for DataFrames, JSON
    otherwise) in :class:`CacheObjectStore`.

    For data whose key pins enough invariants that any hit is
    bit-identical to a fresh fetch, use :class:`ImmutableCache` instead.
    """

    def __init__(
        self,
        *,
        soft_ttl: float,
        hard_ttl: float,
        maxsize: int = 1024,
        immutable: bool = False,
    ):
        if immutable:
            raise TypeError(
                _DEPRECATED_IMMUTABLE_FLAG.format(
                    cls_name="SwrCache", immutable_name="ImmutableCache",
                )
            )
        super().__init__(maxsize=maxsize)
        self.soft_ttl = soft_ttl
        self.hard_ttl = hard_ttl

    def _read(self, key: Any, *, count: bool = True) -> tuple[Any, float, float] | None:
        """Locked read + hard-TTL eviction + hit/miss accounting.

        Returns ``(value, fetched_at, age)`` or None. Every public read
        on this class goes through here so the counters can't drift and
        each read takes the lock exactly once. ``count=False`` is for
        internal re-checks that are part of an already-counted lookup.
        """
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                if count:
                    self._misses += 1
                return None
            value, fetched_at = entry
            age = time.time() - fetched_at
            if age > self.hard_ttl:
                self._cache.pop(key, None)
                if count:
                    self._misses += 1
                return None
            if count:
                self._hits += 1
        return value, fetched_at, age

    def get(self, key: Any) -> tuple[Any, str] | None:
        entry = self._read(key)
        if entry is None:
            return None
        value, _fetched_at, age = entry
        return value, ("fresh" if age <= self.soft_ttl else "stale")

    def get_with_layer(self, key: Any) -> tuple[Any, str, str] | None:
        """Like `get`, but returns `(value, freshness, layer)` so a caller
        timing the lookup can attribute the latency. `layer` is always
        `"l1"` here — the SwrCache itself has no L2; the field exists so
        consumers don't have to type-narrow between SwrCache and
        :class:`LayeredSwrCache` (which overrides this and may return
        `"l2"`).
        """
        result = self.get(key)
        if result is None:
            return None
        value, freshness = result
        return value, freshness, "l1"

    def get_with_meta(self, key: Any) -> tuple[Any, float] | None:
        """Like `get`, but exposes the absolute `fetched_at` timestamp.

        Used by the poll endpoint to decide whether the cache entry is
        newer than a given ticket — independent of soft/hard TTL state.
        """
        entry = self._read(key)
        if entry is None:
            return None
        value, fetched_at, _age = entry
        return value, fetched_at

    def get_full(self, key: Any) -> tuple[Any, str, float] | None:
        """Combined `get` + `get_with_meta`: returns `(value, freshness,
        fetched_at)` or None. Used by the live-mode delta path in
        `lookup_decorations`, which needs all three: freshness to decide
        whether to schedule a background refresh, and fetched_at to
        compute the get_delta_roots time window for targeted fill-in.
        Saves a second cache read.
        """
        entry = self._read(key)
        if entry is None:
            return None
        value, fetched_at, age = entry
        return value, ("fresh" if age <= self.soft_ttl else "stale"), fetched_at


# ============================================================================
# Immutable caches
# ============================================================================


class ImmutableCache(_BaseCacheStorage):
    """Immutable-by-key cache.

    Used for data whose cache key pins enough invariants that any hit is
    bit-identical to a fresh fetch — e.g. ``(ds, mat_version, table)``
    for materialized synapse / soma snapshots, or ``(ds, ft_id,
    parquet_uri)`` for parquet-pinned embedding frames.

    Reads always report ``"fresh"`` and never auto-evict; entries are
    bounded only by ``maxsize`` LRU pressure. There is no TTL — on the
    L1 side, the value stays until LRU evicts it; on the L2 side, the
    bucket lifecycle rule is the single source of expiry. See
    :class:`LayeredImmutableCache` for the L2-backed variant.

    Distinct from :class:`SwrCache` because the immutable contract is
    visible in the type — call sites and reviewers don't have to
    inspect a constructor flag to know which read semantics apply.
    """

    def __init__(self, *, maxsize: int = 1024):
        super().__init__(maxsize=maxsize)

    def _read(self, key: Any, *, count: bool = True) -> tuple[Any, float] | None:
        """Locked read + hit/miss accounting. No TTL gate — the immutable
        contract makes age irrelevant. ``count=False`` is for internal
        re-checks that are part of an already-counted lookup."""
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                if count:
                    self._misses += 1
                return None
            if count:
                self._hits += 1
            value, fetched_at = entry
        return value, fetched_at

    def get(self, key: Any) -> tuple[Any, str] | None:
        entry = self._read(key)
        if entry is None:
            return None
        return entry[0], "fresh"

    def get_with_layer(self, key: Any) -> tuple[Any, str, str] | None:
        result = self.get(key)
        if result is None:
            return None
        value, freshness = result
        return value, freshness, "l1"

    def get_with_meta(self, key: Any) -> tuple[Any, float] | None:
        return self._read(key)

    def get_full(self, key: Any) -> tuple[Any, str, float] | None:
        entry = self._read(key)
        if entry is None:
            return None
        value, fetched_at = entry
        return value, "fresh", fetched_at


# ============================================================================
# Layered (L1 + L2) caches
# ============================================================================


class _BaseLayeredCache(_SingleFlightCacheMixin):
    """Shared L1+L2 fan-out for :class:`LayeredSwrCache` and
    :class:`LayeredImmutableCache`.

    Owns the L2 store resolution, the read-promotion path, and the
    write-with-executor path. Subclasses provide:

    - The L1 cache instance (:class:`SwrCache` vs
      :class:`ImmutableCache`) at construction.
    - The :meth:`_l2_entry_within_ttl` hook deciding whether an L2 hit
      with a given `fetched_at` is recent enough to promote.

    L2 shape: ``None`` (no L2), a bare ``CacheObjectStore``, or a
    ``dict[str, CacheObjectStore]`` keyed by retention class with a
    ``retention_resolver(key)`` callable. The dict-with-resolver shape
    is the production path for decoration mat caches under retention
    classes.
    """

    def __init__(
        self,
        *,
        l1: _BaseCacheStorage,
        l2=None,
        executor=None,
        retention_resolver=None,
    ):
        self._l1 = l1
        self._l2 = l2
        self._executor = executor
        self._retention_resolver = retention_resolver
        self._single_flight = SingleFlight()
        # Layer-attributed counters. The composed L1 keeps its own set,
        # but they can't be reused here: a layered read that misses L1
        # and promotes from L2 registers as (miss, hit) on the inner
        # cache while being a single L2 hit at this level.
        self._stats_lock = threading.Lock()
        self._hits_l1 = 0
        self._hits_l2 = 0
        self._misses = 0
        self._sets = 0
        self._l2_writes = 0
        self._l2_write_drops = 0
        self._sf_waits = 0

    def _bump(self, field: str) -> None:
        with self._stats_lock:
            setattr(self, field, getattr(self, field) + 1)

    def stats(self) -> dict[str, int]:
        """Counters for this layered cache. ``entries`` / ``maxsize``
        describe the in-process L1 (the L2 bucket is unbounded and swept
        by lifecycle rules, so it has no size to report)."""
        l1_stats = self._l1.stats()
        with self._stats_lock:
            return {
                "entries": l1_stats["entries"],
                "maxsize": l1_stats["maxsize"],
                "hits_l1": self._hits_l1,
                "hits_l2": self._hits_l2,
                "misses": self._misses,
                "sets": self._sets,
                "l2_writes": self._l2_writes,
                "l2_write_drops": self._l2_write_drops,
                "single_flight_waits": self._sf_waits,
            }

    def _l2_entry_within_ttl(self, fetched_at: float) -> bool:
        """Decide whether an L2 hit at ``fetched_at`` should be promoted
        to L1. Subclass hook — :class:`LayeredSwrCache` consults
        ``hard_ttl``; :class:`LayeredImmutableCache` always returns True
        (bucket lifecycle is the single expiry source).
        """
        raise NotImplementedError

    def _resolve_l2_store(self, key: Any):
        """Return the active L2 store for `key`, or None if no L2 is
        configured. Handles the three l2-shape cases (None, bare,
        dict-with-resolver)."""
        if self._l2 is None:
            return None
        if not isinstance(self._l2, dict):
            return self._l2
        # Dict-of-stores: consult the resolver. Defensive defaulting
        # to "default" if the resolver isn't set or raises — the worst
        # case is that an entry lands in the default partition, which
        # is the "today's behavior" path.
        retention_class = "default"
        if self._retention_resolver is not None:
            try:
                retention_class = self._retention_resolver(key) or "default"
            except Exception as exc:
                logger.warning(
                    "layered_retention_resolver_failed key=%r: %s: %s",
                    key, type(exc).__name__, exc,
                )
        return self._l2.get(retention_class) or self._l2.get("default")

    def _try_l2(self, key: Any) -> bool:
        """Check L2; on a within-TTL hit, promote to L1 preserving the
        original `fetched_at` and return True. Returns False when L2 is
        absent, the entry doesn't exist, or it's past the subclass's
        TTL gate.

        Defense in depth: :meth:`CacheObjectStore.get` already swallows
        internally, but we wrap anyway so any future L2 implementation
        that *does* raise still degrades to a miss instead of
        propagating an error through every cache reader.
        """
        store = self._resolve_l2_store(key)
        if store is None:
            return False
        try:
            result = store.get(key)
        except Exception as exc:
            logger.warning(
                "layered_l2_get_failed key=%r: %s: %s",
                key, type(exc).__name__, exc,
            )
            return False
        if result is None:
            return False
        value, fetched_at = result
        if not self._l2_entry_within_ttl(fetched_at):
            return False
        self._l1.set_with_timestamp(key, value, fetched_at)
        self._bump("_hits_l2")
        return True

    def get(self, key: Any) -> tuple[Any, str] | None:
        result = self._l1.get(key)  # type: ignore[attr-defined]
        if result is not None:
            self._bump("_hits_l1")
            return result
        if self._try_l2(key):
            return self._l1.get(key)  # type: ignore[attr-defined]
        self._bump("_misses")
        return None

    def get_with_layer(self, key: Any) -> tuple[Any, str, str] | None:
        """Layer-aware variant of `get`. Returns `(value, freshness, layer)`
        where `layer` is `"l1"` for an in-memory hit and `"l2"` for a
        hit promoted from GCS this call. None on miss.

        Why callers want this: the L1 path is microseconds, the L2 path
        is a GCS round-trip (tens to hundreds of ms). Routing the same
        value through both indistinguishably hides where time went on
        a cold-pod warmup. Per-request timing instrumentation reads
        `layer` to pick between `<thing>_l1_hit` and `<thing>_l2_hit`
        stage labels.
        """
        result = self._l1.get(key)  # type: ignore[attr-defined]
        if result is not None:
            value, freshness = result
            self._bump("_hits_l1")
            return value, freshness, "l1"
        if self._try_l2(key):
            promoted = self._l1.get(key)  # type: ignore[attr-defined]
            if promoted is not None:
                value, freshness = promoted
                return value, freshness, "l2"
        self._bump("_misses")
        return None

    def get_with_meta(self, key: Any) -> tuple[Any, float] | None:
        result = self._l1.get_with_meta(key)  # type: ignore[attr-defined]
        if result is not None:
            self._bump("_hits_l1")
            return result
        if self._try_l2(key):
            return self._l1.get_with_meta(key)  # type: ignore[attr-defined]
        self._bump("_misses")
        return None

    def get_with_meta_l1(self, key: Any) -> tuple[Any, float] | None:
        """``get_with_meta`` restricted to the in-process layer.

        The decoration poll endpoint needs this: it runs on a timer in
        every open tab, and falling through to GCS after an L1 eviction
        would turn each poll into a synchronous object-store round-trip —
        for a value that, by construction, cannot be the refresh the
        ticket is waiting on (an L2 entry is some *other* pod's write).
        Counters are left to the composed L1 so poll traffic doesn't
        distort this cache's hit/miss ratio.
        """
        return self._l1.get_with_meta(key)  # type: ignore[attr-defined]

    def get_full(self, key: Any) -> tuple[Any, str, float] | None:
        result = self._l1.get_full(key)  # type: ignore[attr-defined]
        if result is not None:
            self._bump("_hits_l1")
            return result
        if self._try_l2(key):
            return self._l1.get_full(key)  # type: ignore[attr-defined]
        self._bump("_misses")
        return None

    def set(self, key: Any, value: Any) -> None:
        self._l1.set(key, value)
        self._bump("_sets")
        store = self._resolve_l2_store(key)
        if store is None:
            return
        fetched_at = time.time()
        executor = self._executor
        if executor is not None:
            # Default-arg-capture every variable — the late-binding bug
            # CLAUDE.md warns about applies here too. Plain
            # `executor.submit(fn)` signature: L2 writes are idempotent
            # and need no per-key dedup (writes for the same key produce
            # bit-identical bytes since the input value is the same).
            def _write(_store=store, _key=key, _value=value, _ts=fetched_at):
                _store.set(_key, _value, _ts)
            accepted = executor.submit(_write)
            # A bounded executor returns None when its queue is full: the
            # write is dropped, which is fine (L2 is an optimization, and
            # the next request refetches) but must be visible. Duck-typed
            # on `dropped_count` so a plain ThreadPoolExecutor — or a test
            # double whose `submit` returns None — isn't misread as a drop.
            if accepted is None and hasattr(executor, "dropped_count"):
                self._bump("_l2_write_drops")
                logger.warning(
                    "l2_write_dropped key=%r — writer queue full", key,
                )
            else:
                self._bump("_l2_writes")
        else:
            store.set(key, value, fetched_at)
            self._bump("_l2_writes")

    def __contains__(self, key: Any) -> bool:
        return self._l1.__contains__(key)

    def clear(self) -> None:
        self._l1.clear()

    # -- single-flight hooks ---------------------------------------------

    def _sf_fast_get(self, key: Any) -> tuple[Any, str] | None:
        """L1 only — deliberately no L2. Sixteen concurrent cold callers
        must not each pay a GCS round-trip; the leader does it once in
        :meth:`_sf_slow_get`."""
        result = self._l1.get(key)  # type: ignore[attr-defined]
        if result is None:
            return None
        self._bump("_hits_l1")
        return result[0], "l1"

    def _sf_slow_get(self, key: Any) -> tuple[Any, str] | None:
        result = self._l1.get(key)  # type: ignore[attr-defined]
        if result is not None:
            self._bump("_hits_l1")
            return result[0], "l1"
        if self._try_l2(key):
            promoted = self._l1.get(key)  # type: ignore[attr-defined]
            if promoted is not None:
                return promoted[0], "l2"
        self._bump("_misses")
        return None

    def _sf_note_wait(self) -> None:
        self._bump("_sf_waits")


class LayeredSwrCache(_BaseLayeredCache):
    """SwrCache + optional GCS L2. Drop-in replacement for :class:`SwrCache`.

    Read path: L1 first → L2 on miss → promote to L1 with the original
    `fetched_at` preserved (so freshness still reflects when CAVE was
    queried, not when this pod read from GCS).

    Write path: L1 synchronously, L2 via the supplied executor as a
    fire-and-forget job. The executor's submit signature is ``(fn)``;
    L2 writes are idempotent and need no per-key dedup.

    For data whose key pins enough invariants that any hit is
    bit-identical to a fresh fetch, use :class:`LayeredImmutableCache`
    instead.
    """

    def __init__(
        self,
        *,
        soft_ttl: float,
        hard_ttl: float,
        maxsize: int = 1024,
        l2=None,
        executor=None,
        retention_resolver=None,
        immutable: bool = False,
    ):
        if immutable:
            raise TypeError(
                _DEPRECATED_IMMUTABLE_FLAG.format(
                    cls_name="LayeredSwrCache",
                    immutable_name="LayeredImmutableCache",
                )
            )
        super().__init__(
            l1=SwrCache(soft_ttl=soft_ttl, hard_ttl=hard_ttl, maxsize=maxsize),
            l2=l2,
            executor=executor,
            retention_resolver=retention_resolver,
        )
        self.soft_ttl = soft_ttl
        self.hard_ttl = hard_ttl

    def _l2_entry_within_ttl(self, fetched_at: float) -> bool:
        return time.time() - fetched_at <= self.hard_ttl


class LayeredImmutableCache(_BaseLayeredCache):
    """ImmutableCache + optional GCS L2.

    Read path: L1 first → L2 on miss → promote to L1 with the original
    `fetched_at` preserved (informational only — :class:`ImmutableCache`
    doesn't gate on it).

    The L2 path skips any TTL check: the cache key pins immutability
    invariants (e.g. ``mat_version``, ``parquet_uri``), so any hit is
    bit-identical to what the source would return today. Bucket
    lifecycle is the single source of L2 expiry.

    The composed L1 cache is always an :class:`ImmutableCache` — never
    an :class:`SwrCache` — so freshness reads stay consistent across
    L1+L2 promotion.
    """

    def __init__(
        self,
        *,
        maxsize: int = 1024,
        l2=None,
        executor=None,
        retention_resolver=None,
    ):
        super().__init__(
            l1=ImmutableCache(maxsize=maxsize),
            l2=l2,
            executor=executor,
            retention_resolver=retention_resolver,
        )

    def _l2_entry_within_ttl(self, fetched_at: float) -> bool:
        # Immutable contract: bucket lifecycle is the single source of
        # L2 expiry. Any entry that came back from L2 is, by
        # construction, bit-identical to a fresh fetch.
        return True
