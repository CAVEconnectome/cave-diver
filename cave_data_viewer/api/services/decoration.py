"""Stale-while-revalidate decorations for cell-type and per-root-id soma counts.

Both kinds are cached as full per-(ds, mv, table) snapshots — an immutable
columnar object (:mod:`.columnar_lookup`) that behaves as a read-only
`Mapping[int, value]` over every root_id in the table. Caching at this
granularity (one entry per table, not per root_id) means cross-navigation hits
reuse the same in-memory object, and revalidation is one CAVE call regardless
of how many root_ids the request touched. Readers pull records only for the
roots they need (`lookup_records` and friends); nothing on a request path
builds a Python dict per table row.
"""

import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any, Literal

import pandas as pd
from cachetools import TTLCache
from flask import current_app

from .columnar_lookup import (
    DecorationTable,
    OverlayLookup,
    SomaLookup,
    lookup_columns,
    lookup_contains,
    lookup_records,
    soma_cell_ids,
)
from .keys import is_live
from .observability import log_context
from .query_runner import run_query
from .tables import is_view_name
from .timing import timer


def _decoration_query_factory(client, name: str, mat_version, **filters):
    """Return a CAVE query factory for `name`, dispatched to the right
    manager (``views`` for views, ``tables`` for tables).

    Decoration tables are operator-configured at the YAML / URL layer and
    can resolve to either a CAVE table or a materialized view (e.g.
    `aibs_cell_info` is a view). `client.materialize.tables[<view>]`
    raises ``AttributeError: 'TableManager' object has no attribute ...``
    for views, so the fetchers must dispatch.

    Views have no `live_query` and only exist in materialized mode —
    matches the rule enforced by `TableQuery` and documented in CLAUDE.md.
    Raise ``ValueError`` here so the endpoint translates to a 422 instead
    of a 502.
    """
    if is_view_name(client, name):
        if is_live(mat_version):
            raise ValueError(
                f"View {name!r} is only available in materialized mode; "
                "pass an explicit mat_version to use it as a decoration source."
            )
        mgr = client.materialize.views
    else:
        mgr = client.materialize.tables
    return mgr[name](**filters)


import datetime as _dt
import logging

from flask import g

logger = logging.getLogger("cdv.decoration")


_TICKET_TTL_SECONDS = 5 * 60

# How long a minted ticket is allowed to wait for its background refresh
# before poll gives up and reports ``expired``. Deliberately shorter than
# ``_TICKET_TTL_SECONDS`` so that "the refresh never landed" (``expired``)
# stays distinguishable from "this pod never had / no longer has the
# ticket" (``unknown``) — see :meth:`DecorationService.poll_ticket`.
_TICKET_REFRESH_DEADLINE_SECONDS = 2 * 60

# Upper bound on a single cold decoration fetch dispatched from the
# request path. Deliberately a module constant rather than config: it is
# a backstop against a wedged CAVE call holding a gthread worker forever,
# not an operator-tunable latency budget.
_COLD_FETCH_TIMEOUT_SECONDS = 300.0

# How many materialized soma snapshots per datastack the root -> cell_id
# bridge remembers (keys only; see `DecorationService._note_soma_key`).
_SOMA_KEYS_PER_DATASTACK = 16


def _cold_fetch_pool() -> ThreadPoolExecutor:
    """The app-owned pool for request-path cold decoration fetches.

    Built in ``api/__init__.py::_init_cold_fetch_pool``. Falls back to a
    process-wide pool of the same size when there's no app context (unit
    tests calling ``lookup_decorations`` directly), so the fan-out shape
    is identical either way.
    """
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            pool = current_app.extensions.get("dcv_cold_fetch_pool")
            if pool is not None:
                return pool
    except Exception:  # pragma: no cover — flask is a hard dep
        pass
    global _FALLBACK_COLD_POOL
    with _FALLBACK_COLD_POOL_LOCK:
        if _FALLBACK_COLD_POOL is None:
            _FALLBACK_COLD_POOL = ThreadPoolExecutor(
                max_workers=8, thread_name_prefix="cdv-cold-fetch-fallback"
            )
        return _FALLBACK_COLD_POOL


_FALLBACK_COLD_POOL: ThreadPoolExecutor | None = None
_FALLBACK_COLD_POOL_LOCK = threading.Lock()


def _l1_meta(cache, key) -> tuple[Any, float] | None:
    """`get_with_meta` restricted to the in-process (L1) layer.

    ``LayeredSwrCache.get_with_meta`` falls through to GCS on an L1 miss.
    The poll endpoint is called on a timer by every open tab, so a
    fall-through there turns each poll into a synchronous GCS round-trip
    after an L1 eviction — and an L2 read can only ever return the value
    a *different* pod already wrote, which by construction is not the
    refresh this ticket is waiting on. Poll therefore reads L1 only.

    A layered cache exposes ``get_with_meta_l1`` for exactly this; a
    plain ``SwrCache`` is its own L1, so its ``get_with_meta`` already
    has the required semantics.
    """
    reader = getattr(cache, "get_with_meta_l1", cache.get_with_meta)
    return reader(key)


def _row_digest(rec: dict[str, Any]) -> int:
    """Cheap order-independent digest of one served decoration record.

    Tickets keep this instead of the record itself — see
    :meth:`DecorationService.mint_ticket`. ``repr`` normalizes values that
    aren't hashable (lists, positions) at negligible cost for the handful
    of small scalars a decoration record holds.
    """
    return hash(tuple(sorted((k, repr(v)) for k, v in rec.items())))


def _poll_visible(
    rec: dict[str, Any],
    *,
    soma_included: bool,
    table_prefixes: tuple[str, ...],
) -> dict[str, Any]:
    """Project a served record down to the keys a poll can recompute.

    Poll rebuilds `num_soma` / `cell_id` from the soma cache and
    `<table>.<col>` from the caches of the tables that were stale. It
    never revisits `pt_position` (internal scaffolding, stripped before
    serialization) or columns from tables that were already fresh, so
    those keys must be excluded from the digest — otherwise every row
    would compare as changed on every poll.
    """
    out: dict[str, Any] = {}
    if soma_included:
        if "num_soma" in rec:
            out["num_soma"] = rec["num_soma"]
        if "cell_id" in rec:
            out["cell_id"] = rec["cell_id"]
    if table_prefixes:
        for k, v in rec.items():
            if k.startswith(table_prefixes):
                out[k] = v
    return out


class DecorationService:
    """Holds the SWR caches, ticket store, and worker pool for one Flask app."""

    def __init__(self, app):
        from .swr import (
            LayeredSwrCache,
        )  # local import: avoid cycles at module-load time
        from .revalidation import RevalidationExecutor
        from .cache_lifecycle import retention_class_for

        self._app = app
        # Two distinct executors:
        # - `self.executor` (RevalidationExecutor): runs decoration
        #   revalidation closures (`_refresh_soma`, `_refresh_table`)
        #   which need a Flask app context (CAVEclient setup) and
        #   per-key dedup (avoid stampeding refetches on the same
        #   (ds, mv, table) snapshot).
        # - `dcv_l2_writer` (BoundedExecutor, owned by
        #   `_init_l2_immutable_caches`): used by every LayeredSwrCache
        #   for fire-and-forget L2 writes. L2 writes don't need app
        #   context and are idempotent for a given cache key, so the
        #   simpler executor is the right tool; its queue is bounded
        #   because each pending job pins a whole snapshot in memory.
        self.executor = RevalidationExecutor(
            app, max_workers=app.config["DECORATION_REVALIDATION_WORKERS"]
        )
        l2_writer = app.extensions.get("dcv_l2_writer")
        if "dcv_l2_stores" not in app.extensions:
            raise RuntimeError(
                "dcv_l2_stores must be initialized before DecorationService"
            )
        l2 = app.extensions["dcv_l2_stores"]  # {} when bucket is unset

        # Retention resolver — consulted on every L2 read/write to pick
        # `default` vs `longlived`. Decoration cache keys are tuples
        # `(ds, mat_version, table)`; we pull (ds, mv) and let the
        # longlived registry decide. The resolver closes over the running
        # app so it can lazily fetch the registry from extensions.
        def _resolve_retention(key) -> str:
            if not isinstance(key, tuple) or len(key) < 2:
                return "default"
            ds, mat_version = key[0], key[1]
            registry = app.extensions.get("dcv_longlived_registry")
            if registry is None:
                return "default"
            return retention_class_for(registry, ds, mat_version)

        # Per-kind L2 dicts keyed by retention class. When `l2` is empty
        # (no GCS), `_l2_for_kind` returns None and the LayeredSwrCache
        # short-circuits to L1-only.
        def _l2_for_kind(kind: str):
            if not l2:
                return None
            return {retention: l2[retention][kind] for retention in l2}

        # Both modes use LayeredSwrCache; live-mode caches just pass `l2=None`
        # to short-circuit the disk layer. Short live-mode TTLs (seconds–
        # minutes) make a GCS round-trip a net loss on those reads, and a
        # snapshot of "live" data is meaningless across pod restarts anyway.
        # `LayeredSwrCache(l2=None)` is bit-identical to a plain SwrCache —
        # see `_resolve_l2_store` early-out — so this is purely a cache-
        # primitive consolidation, no behavior change.
        #
        # Two caches: `num_soma_*` (per-soma-table count + cell_id summary)
        # and `table_decorations_*` (generic annotation table snapshot).
        # Every annotation table the SPA names in `decoration_tables` —
        # including cell-type tables — uses the generic table cache; there's
        # no longer a dedicated cell_type cache slot since the wire format
        # and processing are identical to any other decoration table.
        self.num_soma_mat = LayeredSwrCache(
            soft_ttl=app.config["CACHE_DECORATION_SOFT_TTL_SECONDS"],
            hard_ttl=app.config["CACHE_DECORATION_HARD_TTL_SECONDS"],
            l2=_l2_for_kind("num_soma"),
            executor=l2_writer,
            retention_resolver=_resolve_retention,
        )
        self.num_soma_live = LayeredSwrCache(
            soft_ttl=app.config["CACHE_DECORATION_LIVE_SOFT_TTL_SECONDS"],
            hard_ttl=app.config["CACHE_DECORATION_LIVE_HARD_TTL_SECONDS"],
            l2=None,
        )
        self.table_decorations_mat = LayeredSwrCache(
            soft_ttl=app.config["CACHE_DECORATION_SOFT_TTL_SECONDS"],
            hard_ttl=app.config["CACHE_DECORATION_HARD_TTL_SECONDS"],
            maxsize=64,  # # of distinct (ds, mv, table) snapshots in memory
            l2=_l2_for_kind("table"),
            executor=l2_writer,
            retention_resolver=_resolve_retention,
        )
        self.table_decorations_live = LayeredSwrCache(
            soft_ttl=app.config["CACHE_DECORATION_LIVE_SOFT_TTL_SECONDS"],
            hard_ttl=app.config["CACHE_DECORATION_LIVE_HARD_TTL_SECONDS"],
            maxsize=64,
            l2=None,
        )
        # Tickets: short-lived per-request digests so the SPA's poll can
        # compute deltas. `TTLCache` is not thread-safe and this store is
        # written from every gthread request worker and read from every
        # poll, so all access goes through `_tickets_lock` — same shape as
        # `_BaseCacheStorage` in `swr.py`.
        self.tickets: TTLCache = TTLCache(maxsize=4096, ttl=_TICKET_TTL_SECONDS)
        self._tickets_lock = threading.Lock()
        # Materialized soma-cache keys per (un-aliased) datastack, most
        # recent last. Lets `cell_id.root_ids_to_cell_ids` answer from a
        # soma table already in L1 instead of having every soma row copied
        # into its per-root cache. Keys only — the values stay in the
        # budgeted cache, and an evicted entry is simply a miss.
        self._soma_keys: dict[str, OrderedDict] = {}
        self._soma_keys_lock = threading.Lock()

    def _note_soma_key(self, ds: str, mat_version, key) -> None:
        """Remember a materialized soma snapshot now in L1 (see
        :meth:`soma_cell_ids_from_l1`). Live snapshots are skipped: live
        cell ids drift, so they were never a root -> cell source."""
        if is_live(mat_version):
            return
        with self._soma_keys_lock:
            keys = self._soma_keys.setdefault(ds, OrderedDict())
            keys.pop(key, None)
            keys[key] = None
            while len(keys) > _SOMA_KEYS_PER_DATASTACK:
                keys.popitem(last=False)

    def soma_cell_ids_from_l1(self, ds: str, root_ids) -> dict[int, int | None]:
        """root -> cell_id from materialized soma snapshots already in L1.

        Read-only and L1-only: no CAVE call, no GCS read. A single-soma
        root maps to its cell id, a multi-soma root to ``None``
        (ambiguous); a root no cached soma table carries is absent from
        the result. Newest snapshot first. Same answers the per-root
        cache used to get from a bulk copy of every soma row — a root id
        is frozen, so the pair holds for any mat_version.
        """
        with self._soma_keys_lock:
            keys = list(reversed(self._soma_keys.get(ds, ())))
        out: dict[int, int | None] = {}
        remaining = [int(r) for r in root_ids]
        for key in keys:
            if not remaining:
                break
            meta = _l1_meta(self.num_soma_mat, key)
            if meta is None:
                continue
            found = soma_cell_ids(meta[0], remaining)
            if found:
                out.update(found)
                remaining = [r for r in remaining if r not in found]
        return out

    def cache_for(self, kind: Literal["num_soma", "table"], live: bool):
        if kind == "table":
            return self.table_decorations_live if live else self.table_decorations_mat
        return self.num_soma_live if live else self.num_soma_mat

    def refresh_cache(
        self,
        *,
        kind: Literal["num_soma", "table"],
        ds: str,
        mat_version,
        table: str,
        client,
        soma_root_id_column: str = "pt_root_id",
        timestamp=None,
        stages: dict | None = None,
    ) -> SomaLookup | DecorationTable:
        """Unconditional fetch -> cache.set.

        This is the *revalidation* writer: it always re-queries CAVE and
        overwrites the entry, which is the whole point of a background
        refresh on a stale key. The request-path cold miss goes through
        :meth:`load_cold` instead, which adds single-flight so a burst
        of concurrent cold requests costs one CAVE query.

        Fetcher dispatch and cache-key construction (via
        :func:`decoration_cache_key`, which applies the alias) happen
        here, in exactly one place, so the writers can't drift. Returns
        the freshly fetched lookup so callers can use it directly.
        """
        from .cache_accessors import decoration_cache_key

        live = is_live(mat_version)
        value = self._fetch_snapshot(
            kind=kind,
            ds=ds,
            mat_version=mat_version,
            table=table,
            client=client,
            soma_root_id_column=soma_root_id_column,
            timestamp=timestamp,
            stages=stages,
        )
        # The accessor's key builder applies cache_datastack() so every
        # writer lands on the same key the request-path readers consult.
        key = decoration_cache_key(ds, mat_version, table)
        self.cache_for(kind, live).set(key, value)
        if kind == "num_soma":
            self._note_soma_key(ds, mat_version, key)
        return value

    def load_cold(
        self,
        *,
        kind: Literal["num_soma", "table"],
        ds: str,
        mat_version,
        table: str,
        client,
        soma_root_id_column: str = "pt_root_id",
        timestamp=None,
        stages: dict | None = None,
    ) -> SomaLookup | DecorationTable:
        """Request-path cold miss: fetch under single-flight.

        Differs from :meth:`refresh_cache` in exactly one way — it goes
        through the cache's ``get_or_fetch``, so (a) a value another
        thread just stored is reused instead of re-queried, (b) an L2
        entry is consulted once by the leader rather than once per
        waiting request, and (c) concurrent misses on the same
        ``(ds, mv, table)`` collapse to a single CAVE round-trip.

        Never use this for revalidation: a stale-but-servable entry is a
        hit here, so a revalidation routed through it would refresh
        nothing.
        """
        from .cache_accessors import decoration_cache_key

        cache = self.cache_for(kind, is_live(mat_version))
        key = decoration_cache_key(ds, mat_version, table)

        def _fetch() -> SomaLookup | DecorationTable:
            return self._fetch_snapshot(
                kind=kind,
                ds=ds,
                mat_version=mat_version,
                table=table,
                client=client,
                soma_root_id_column=soma_root_id_column,
                timestamp=timestamp,
                stages=stages,
            )

        value = cache.get_or_fetch(key, _fetch)
        if kind == "num_soma":
            # Also covers an L2 promotion, which never reaches `_fetch`.
            self._note_soma_key(ds, mat_version, key)
        return value

    def _fetch_snapshot(
        self,
        *,
        kind: Literal["num_soma", "table"],
        ds: str,
        mat_version,
        table: str,
        client,
        soma_root_id_column: str,
        timestamp,
        stages: dict | None,
    ) -> SomaLookup | DecorationTable:
        """Fetcher dispatch, without the cache write. Both writers above
        compose it with their own storage policy."""
        if kind == "num_soma":
            value = _fetch_num_soma_table(
                client,
                table,
                mat_version,
                soma_root_id_column=soma_root_id_column,
                stages=stages,
                timestamp=timestamp,
            )
        else:
            value = _fetch_decoration_table(
                client,
                table,
                mat_version,
                stages=stages,
                timestamp=timestamp,
            )
        # The soma table is also a (root_id, cell_id) source. It used to be
        # copied row by row into `cell_id._root_to_cell`; the bridge now
        # reads the cached lookup itself (`soma_cell_ids_from_l1`), which
        # the writers above register once the value is in L1.
        return value

    def stats(self) -> dict[str, int]:
        """Ticket-store size, for the cache-observability endpoint. Read
        under the ticket lock — `TTLCache.__len__` walks the expiry
        structure and is not safe against concurrent mutation."""
        with self._tickets_lock:
            return {"tickets": len(self.tickets)}

    # --- Tickets --------------------------------------------------------------

    def mint_ticket(
        self,
        *,
        ds: str,
        mat_version: int | str | None,
        soma_table: str | None,
        served: dict[int, dict],
        soma_included: bool,
        soma_served_at: float | None,
        table_served_at: dict[str, float],
        minted_at: float,
    ) -> str:
        """Record what this request served, so a later poll can tell
        whether the caches have moved on — and by how much.

        **Readiness contract.** A source (the soma table, or one
        decoration table) is *ready* when its cache entry's ``fetched_at``
        is strictly newer than the ``fetched_at`` of the entry this
        request actually served. That is the invariant this method
        persists: ``soma_served_at`` / ``table_served_at`` are the
        ``fetched_at`` values read out of the cache during the request,
        recorded only for the sources that were stale (and therefore had
        a background refresh queued).

        This is deliberately *not* "``fetched_at >= minted_at``". Minting
        happens at the end of a request that may have queued its
        refreshes hundreds of milliseconds earlier, and
        ``RevalidationExecutor.submit`` dedups against a refresh an
        *earlier* request already started. Either way a refresh can land
        before the ticket exists, which under a mint-time watermark
        leaves ``fetched_at < minted_at`` forever and the ticket never
        becomes ready. Comparing against what was served has no such
        race: any write after our read is, by definition, the newer data
        the poll is waiting for.

        **Memory.** The ticket keeps a per-root digest of the served
        record, never the record itself: 4096 live tickets × a full
        partner map is megabytes per ticket. On poll a changed digest
        emits the freshly-computed record for that root, which the SPA
        merges exactly as it merged the old per-key diff.
        """
        ticket_id = uuid.uuid4().hex
        # Digest only the keys a poll can recompute. `pt_position` and
        # decorations from non-stale tables are served but never revisited,
        # so including them would make every row look changed forever.
        table_prefixes = tuple(f"{tbl}." for tbl in table_served_at)
        rows: dict[int, int] = {}
        for rid, rec in served.items():
            rows[int(rid)] = _row_digest(
                _poll_visible(rec, soma_included=soma_included,
                              table_prefixes=table_prefixes)
            )
        ticket = {
            "ds": ds,
            "mat_version": mat_version,
            "soma_table": soma_table,
            "soma_included": soma_included,
            "rows": rows,
            "minted_at": minted_at,
            # `fetched_at` of the entries actually served, for the stale
            # sources only. Fresh hits and cold fetches are already final
            # at request time and must not gate readiness.
            "soma_served_at": soma_served_at,
            "table_served_at": dict(table_served_at),
        }
        with self._tickets_lock:
            self.tickets[ticket_id] = ticket
        return ticket_id

    def ticket_datastack(self, ticket_id: str) -> str | None:
        """The datastack a ticket was minted for, or `None` if this pod
        holds no such ticket. Lets the poll route authorize against the
        datastack before any ticket content is read."""
        with self._tickets_lock:
            ticket = self.tickets.get(ticket_id)
        return None if ticket is None else ticket["ds"]

    def poll_ticket(self, ticket_id: str) -> dict:
        """Report whether the refreshes this ticket waits on have landed.

        Statuses:

        - ``ready`` — every stale source now has a cache entry newer than
          the one served; ``deltas`` carries the corrected records.
        - ``in_flight`` — at least one refresh hasn't landed yet.
        - ``expired`` — the ticket exists but its refreshes did not land
          within ``_TICKET_REFRESH_DEADLINE_SECONDS``. The served data is
          stale-but-valid; the client should stop polling.
        - ``unknown`` — no such ticket on this pod. Either the poll was
          routed to a pod that never minted it, or the ticket aged out of
          the store entirely. Same client action as ``expired``, but a
          distinct cause: it says nothing about whether a refresh landed.

        Reads are L1-only (see :func:`_l1_meta`) — a poll must never turn
        into a synchronous GCS round-trip.
        """
        from .cache_accessors import decoration_cache_key

        with self._tickets_lock:
            ticket = self.tickets.get(ticket_id)
        if ticket is None:
            return {"status": "unknown"}
        live = is_live(ticket["mat_version"])
        soma_table = ticket["soma_table"]
        ds = ticket["ds"]
        mv = ticket["mat_version"]
        soma_served_at = ticket.get("soma_served_at")
        table_served_at: dict[str, float] = ticket.get("table_served_at") or {}
        expired = (
            time.time() - ticket["minted_at"] > _TICKET_REFRESH_DEADLINE_SECONDS
        )

        def _waiting() -> dict:
            return (
                {"status": "expired"}
                if expired
                else {"status": "in_flight", "retry_after": 2}
            )

        # Readiness is a timestamp comparison against what we served, NOT a
        # fresh/stale check: a refreshed value can immediately re-stale
        # under soft TTL, which would never let the ticket become ready.
        #
        # `decoration_cache_key` applies the cache-namespace alias so
        # readers here match the writes performed by
        # `refresh_cache` / `lookup_decorations`.
        soma_lookup = None
        if soma_table:
            soma_cache = self.cache_for("num_soma", live)
            meta = _l1_meta(soma_cache, decoration_cache_key(ds, mv, soma_table))
            if meta is None:
                # Entry evicted (hard TTL) before its refresh landed — only
                # blocks readiness if soma was the thing being refreshed.
                if soma_served_at is not None:
                    return _waiting()
            else:
                if soma_served_at is not None and meta[1] <= soma_served_at:
                    return _waiting()
                soma_lookup = meta[0]

        # Every decoration table that was stale needs its background refresh
        # to have landed before the ticket can be `ready`. The soma-only
        # poll used to skip this entirely — a request that went stale on a
        # cell-type / annotation table reported `ready` with empty deltas
        # (or `in_flight` forever when a soma table was also present), and
        # the stale annotation values were never corrected.
        table_lookups: dict[str, Mapping[int, dict]] = {}
        table_cache = self.cache_for("table", live)
        for tbl, served_at in table_served_at.items():
            meta = _l1_meta(table_cache, decoration_cache_key(ds, mv, tbl))
            if meta is None or meta[1] <= served_at:
                return _waiting()
            # Snapshots are `{root: [record, ...]}`; the poll compares the
            # same m:1 projection the request served.
            table_lookups[tbl] = unambiguous_rows(meta[0] or {})

        # The digests stored at mint time cover exactly this projection. If
        # the soma entry vanished between mint and poll the projections no
        # longer line up, so fall back to emitting every recomputed record
        # rather than silently comparing different key sets.
        comparable = (soma_lookup is not None) == bool(ticket.get("soma_included"))
        rows: dict[int, int] = ticket["rows"]

        # Records for just the ticket's roots, one vectorized read per
        # source — never a walk of the whole cached table.
        soma_recs = (
            lookup_records(soma_lookup, rows) if soma_lookup is not None else None
        )
        table_recs = {
            tbl: lookup_records(tbl_data, rows)
            for tbl, tbl_data in table_lookups.items()
        }

        deltas: dict[int, dict[str, Any]] = {}
        for rid, served_digest in rows.items():
            current: dict[str, Any] = {}
            if soma_recs is not None:
                soma_rec = soma_recs.get(rid) or {}
                current["num_soma"] = int(soma_rec.get("num_soma", 0))
                if "cell_id" in soma_rec:
                    current["cell_id"] = soma_rec["cell_id"]
            for tbl, recs in table_recs.items():
                for k, v in (recs.get(rid) or {}).items():
                    current[f"{tbl}.{k}"] = v
            if not current:
                continue
            # A record whose digest is unchanged needs no wire traffic.
            # Changed records ship whole; the SPA spreads them over the row,
            # so the merged result matches the old per-key diff exactly.
            # There is still no "removed key" channel — a decoration value
            # that disappeared on refresh is not reconciled (pre-existing).
            if comparable and _row_digest(current) == served_digest:
                continue
            deltas[rid] = current
        return {"status": "ready", "deltas": deltas}


def mint_table_ticket(
    *,
    ds: str,
    mat_version: int | str | None,
    served: dict[int, dict],
    table_served_at: dict[str, float],
) -> str:
    """Mint a revalidation ticket for a decoration-table-only request.

    Thin wrapper over :meth:`DecorationService.mint_ticket` for callers with
    no soma table in play — the table browser, whose merge is namespaced
    `<table>.<col>` throughout and never contributes the flat
    `num_soma` / `cell_id` keys.

    `poll_ticket` handles `soma_table=None` (it skips the soma read and the
    `comparable` check still lines up, because `soma_included` is false on
    both sides), but this is its first caller, so
    `tests/test_decoration_tickets.py` covers that branch explicitly.
    """
    return get_decoration_service().mint_ticket(
        ds=ds,
        mat_version=mat_version,
        soma_table=None,
        served=served,
        soma_included=False,
        soma_served_at=None,
        table_served_at=table_served_at,
        # `time.time()`, not `time.monotonic()` — `poll_ticket` computes the
        # expiry as `time.time() - minted_at`, so a monotonic stamp (seconds
        # since boot) makes that difference enormous and the ticket reports
        # `expired` on its very first poll.
        minted_at=time.time(),
    )


def init_decoration_service(app) -> DecorationService:
    service = DecorationService(app)
    app.extensions["dcv_decoration"] = service
    return service



def get_decoration_service() -> DecorationService:
    return current_app.extensions["dcv_decoration"]


# -- Fetchers (live and materialized share the body; only run_query branches) -

# Single fetcher for every annotation table the SPA names in
# `decoration_tables`. Cell-type tables and any other operator-curated
# decoration use the same path — there's no longer a dedicated
# `_fetch_cell_type_table` shim, since the wire format and processing
# are identical.


def _fetch_decoration_table(
    client,
    table: str,
    mat_version,
    *,
    stages: dict | None = None,
    timestamp=None,
) -> DecorationTable:
    """Fetch a generic annotation table whole, return `{root_id: [record, ...]}`
    as a columnar :class:`DecorationTable`.

    Skips system/positional/reference columns; keeps user-meaningful annotation
    fields (cell_type, status flags, scores, free text, …). Rows whose root id
    appears more than once in the table are dropped — an ambiguous mapping —
    so the joined value is always unambiguous per partner.

    `stages` accepts an explicit dict for use from worker threads where
    `flask.g` isn't reachable; cold parallel fetches dispatched from
    `lookup_decorations` use this path to surface per-table CAVE time.

    `timestamp` is the request's pinned consistency timestamp (live mode
    only). When set, the live_query underneath uses it so this fetch is
    consistent with synapse + soma queries in the same request. None for
    materialized mode (timestamp irrelevant) and for background
    revalidation (no per-request consistency contract — falls back to
    `now()`).
    """
    qf = _decoration_query_factory(client, table, mat_version)
    with timer(f"decoration_query[{table}]", stages=stages):
        df = run_query(
            qf, live=is_live(mat_version), timestamp=timestamp, split_positions=True
        )
    return _decoration_df_to_lookup(df)


def _decoration_df_to_lookup(df) -> DecorationTable:
    """Shared post-fetch processing for decoration tables: column filtering,
    then `{root_id: [record, ...]}` preserving EVERY row for a root.

    **Why a list.** A decoration is only interpretable when it is m:1 onto
    cells — one annotation per root. Real tables are not always that: a
    table can carry two rows for the same root with different values, and a
    merge over such a table cannot be read (which value is "the" value?).

    This used to `drop_duplicates(subset=root_col, keep=False)` right here,
    which discarded *both* rows and cached only the survivors. That made
    the violation invisible: the affected cells rendered blank, exactly
    like cells that genuinely have no annotation, and the original rows
    were gone from the cache so nothing downstream could tell the two
    apart or explain the gap.

    So the cache keeps what CAVE returned. Consumers that need the m:1
    view call :func:`unambiguous_rows`, which reproduces the old behavior
    exactly; :func:`ambiguous_roots` names the roots that violate it so the
    violation can be disclosed instead of silently swallowed.

    Rows with a missing or `0` root are still dropped — that is not
    ambiguity, it is an unusable key. So are rows none of whose kept
    columns has a value.

    **Storage.** The result is a :class:`DecorationTable`: numpy columns
    (strings as categorical codes) behind a read-only `Mapping` with the
    old dict's semantics. A dict per row cost ~430 bytes a row and peaked
    at twice that while being built; the column filtering rules live in
    :meth:`DecorationTable.from_frame`.
    """
    return DecorationTable.from_frame(df)


def unambiguous_rows(snapshot: Mapping[int, list[dict]]) -> Mapping[int, dict]:
    """The m:1 view of a snapshot: `{root_id: record}` for roots carrying
    exactly one row.

    This is what every merge path wants, and it reproduces the historical
    behavior byte for byte — a root with several rows contributes nothing,
    because there is no defensible way to pick one. The difference from
    before is only that the discarded rows still exist, so the omission can
    be counted and explained rather than looking like absent data.

    For a cached :class:`DecorationTable` this is a view over the same
    arrays (no copy, O(1)); a plain dict still gets a dict.
    """
    if isinstance(snapshot, DecorationTable):
        return snapshot.unambiguous()
    return {rid: rows[0] for rid, rows in snapshot.items() if len(rows) == 1}


def ambiguous_roots(snapshot: Mapping[int, list[dict]]) -> list[int]:
    """Roots carrying more than one row — i.e. where the table is not m:1.

    Sorted so callers can report a stable sample.
    """
    if isinstance(snapshot, DecorationTable):
        return snapshot.ambiguous_roots()
    return sorted(rid for rid, rows in snapshot.items() if len(rows) > 1)


def _fetch_decoration_table_filtered(
    client,
    table: str,
    mat_version,
    root_ids: list[int],
    *,
    stages: dict | None = None,
    timestamp=None,
) -> DecorationTable:
    """Filtered counterpart to `_fetch_decoration_table` — fetch only rows
    whose pt_root_id is in `root_ids`.

    Used by the live-mode delta-driven path: when the bulk cache has a
    slightly stale snapshot, `get_delta_roots` tells us which root_ids
    changed since the snapshot was taken; this function pulls fresh data
    just for those affected partners. ~1-100 rows per call instead of
    ~80K, so cost is bounded by the recent-edit set rather than the
    full table size.

    Empty `root_ids` short-circuits — no CAVE round-trip.
    """
    if not root_ids:
        return DecorationTable.empty()
    qf = _decoration_query_factory(
        client, table, mat_version, pt_root_id=list(root_ids)
    )
    with timer(f"decoration_query_filtered[{table}]", stages=stages):
        df = run_query(
            qf, live=is_live(mat_version), timestamp=timestamp, split_positions=True
        )
    return _decoration_df_to_lookup(df)


# -- Live-mode delta-driven helpers --------------------------------------------


def _new_roots_since(
    client, snapshot_time: float, target_time: _dt.datetime
) -> set[int]:
    """Roots created between `snapshot_time` (Unix seconds) and
    `target_time` (datetime). Result is cached on `flask.g` so multiple
    decoration tables in one request share a single chunkedgraph round-
    trip; per-request entries keyed by `(snapshot_time, target_time)`.

    Returns an empty set on chunkedgraph errors (cache too old, network
    blip) — caller falls back to bulk-cached snapshot semantics. The
    soft TTL on the underlying SWR cache (5 min for live mode) bounds
    how stale the snapshot can be; `get_delta_roots` retention is
    typically much longer.
    """
    snapshot_dt = _dt.datetime.fromtimestamp(snapshot_time, tz=_dt.timezone.utc)
    cache_key = (snapshot_dt, target_time)

    try:
        per_request = g.setdefault("delta_roots_cache", {})
        if cache_key in per_request:
            return per_request[cache_key]
    except RuntimeError:
        per_request = None

    with timer("get_delta_roots"):
        try:
            delta = client.chunkedgraph.get_delta_roots(snapshot_dt, target_time)
        except Exception as exc:
            logger.warning(
                "get_delta_roots failed (%s: %s); falling back to bulk-snapshot semantics",
                type(exc).__name__,
                exc,
            )
            delta = None

    new_roots = _extract_new_roots(delta)
    if per_request is not None:
        per_request[cache_key] = new_roots
    return new_roots


def _extract_new_roots(delta) -> set[int]:
    """Pull the 'newly created roots' list out of `get_delta_roots`'s
    return value. Defensive against API shape — caveclient versions have
    historically returned tuple, dict, or namedtuple. We only need the
    `new` list (newly-created roots that may now appear as partners);
    the `expired` list isn't useful here because synapse_query at
    T_pinned won't surface expired roots in the partner set anyway.
    """
    if delta is None:
        return set()
    new = None
    if isinstance(delta, tuple) and len(delta) == 2:
        # Convention: (expired, new)
        _expired, new = delta
    elif isinstance(delta, dict):
        new = delta.get("new_roots") or delta.get("new")
    elif hasattr(delta, "new_roots"):
        new = delta.new_roots
    if not new:
        return set()
    return {int(r) for r in new}


def _apply_live_delta(
    *,
    snapshot: Mapping[int, dict],
    snapshot_time: float,
    partner_ids: list[int],
    target_time: _dt.datetime,
    client,
    fetcher,
    request_stages: dict | None,
) -> Mapping[int, dict]:
    """Overlay fresh data on top of a (slightly stale) bulk snapshot.

    Strategy (Option D — bulk-cache + targeted-fill-in):
      1. Compute new roots in the (snapshot_time, target_time) window
         via `get_delta_roots`. Bounded to whatever's been edited
         dataset-wide in that window (typically tens of roots, not
         thousands).
      2. Determine "affected" partners — root_ids in `partner_ids` that
         are EITHER in the new-roots set (recent edits) OR absent from
         the snapshot entirely (cold-cache-vs-existing-id edge case).
      3. Targeted fetch (`pt_root_id__in=affected`) at `target_time` —
         small CAVE call, bounded by the affected count.
      4. Merge: snapshot for unaffected partners, fresh values for
         affected ones. Snapshot keys not in `partner_ids` are
         irrelevant to the served lookup so they pass through unchanged.

    `fetcher(root_ids, *, timestamp, stages)` is the per-table filtered
    fetch helper (`_fetch_decoration_table_filtered` or its soma
    cousin). Same signature so this function works generically.

    No-op when `snapshot` is None (cold cache — caller falls back to
    bulk fetch) or when there's nothing to fill in.

    The merge is an :class:`OverlayLookup` (fresh wins, base untouched),
    not a copy: the base is the whole cached table, and copying it per
    request is exactly the cost the columnar cache exists to avoid.
    """
    if not snapshot or not partner_ids:
        return snapshot or {}

    new_roots = _new_roots_since(client, snapshot_time, target_time)

    # Affected = recently-edited partners ∪ partners missing from the
    # snapshot entirely (covers the case where a partner appeared in
    # the table after the snapshot was taken, regardless of whether it
    # got flagged as a "new root" in the chunkedgraph delta).
    partner_set = {int(p) for p in partner_ids}
    in_snapshot = lookup_contains(snapshot, partner_set)
    absent = {p for p, present in in_snapshot.items() if not present}
    affected = (new_roots & partner_set) | absent
    if not affected:
        return snapshot

    fresh = fetcher(
        sorted(affected),
        timestamp=target_time,
        stages=request_stages,
    )
    # Overlay rather than copy: the cached snapshot is never mutated, and
    # never duplicated either.
    return OverlayLookup(snapshot, fresh)


def _is_missing(v) -> bool:
    """True for None / NaN / pd.NA / NaT — but False for arrays and lists.
    Used during decoration extraction so nullable-dtype rows don't carry
    `pd.NA` through to the JSON encoder.
    """
    if v is None:
        return True
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _fetch_num_soma_table(
    client,
    soma_table: str,
    mat_version,
    soma_root_id_column: str = "pt_root_id",
    *,
    stages: dict | None = None,
    timestamp=None,
) -> SomaLookup:
    """Per-root-id soma decoration: `{num_soma, cell_id?, pt_position?}`.

    `cell_id` and `pt_position` are included only when a root id has exactly
    one row in the soma/nucleus table — i.e. an unambiguous persistent
    identifier and a single point. Multi-row root ids (proofreading hasn't
    separated them yet, or genuinely a single object spanning multiple nuclei)
    get `num_soma` but no `cell_id` / `pt_position`.

    Positions are returned in nanometers (`desired_resolution=[1,1,1]`) so the
    spatial service can pass them straight into a `_nm` standard_transform.
    """
    qf = _decoration_query_factory(client, soma_table, mat_version)
    with timer(f"decoration_query[{soma_table}]", stages=stages):
        df = run_query(
            qf,
            live=is_live(mat_version),
            timestamp=timestamp,
            split_positions=True,
            desired_resolution=[1, 1, 1],
            select_columns=[soma_root_id_column, "id", "pt_position"],
        )
    return _soma_df_to_lookup(df, soma_root_id_column)


def _soma_df_to_lookup(df, soma_root_id_column: str) -> SomaLookup:
    """Shared post-fetch processing for the soma table. Per-partner
    groupby + dedup logic — multi-nucleus partners get `num_soma` only
    (cell_id/pt_position omitted as ambiguous). Used by both bulk and
    filtered fetchers so output semantics are identical.

    Returns a columnar :class:`SomaLookup` — per-root arrays behind a
    read-only `Mapping` with the old dict's semantics and records — rather
    than one dict per root, which cost ~300 bytes a root.
    """
    return SomaLookup.from_frame(df, soma_root_id_column)


def _fetch_num_soma_table_filtered(
    client,
    soma_table: str,
    mat_version,
    root_ids: list[int],
    soma_root_id_column: str = "pt_root_id",
    *,
    stages: dict | None = None,
    timestamp=None,
) -> SomaLookup:
    """Filtered counterpart to `_fetch_num_soma_table` — fetch only soma
    rows whose root id is in `root_ids`. Same return shape; same dedup
    semantics for multi-nucleus partners."""
    if not root_ids:
        return SomaLookup.empty()
    qf = _decoration_query_factory(
        client, soma_table, mat_version, **{soma_root_id_column: list(root_ids)}
    )
    with timer(f"decoration_query_filtered[{soma_table}]", stages=stages):
        df = run_query(
            qf,
            live=is_live(mat_version),
            timestamp=timestamp,
            split_positions=True,
            desired_resolution=[1, 1, 1],
            select_columns=[soma_root_id_column, "id", "pt_position"],
        )
    return _soma_df_to_lookup(df, soma_root_id_column)


# -- Lookup with SWR semantics --------------------------------------------------


@dataclass(frozen=True)
class TableSnapshot:
    """One decoration table's snapshot, plus how much to trust it.

    ``status`` is the field that matters and the reason this type exists:

    - ``fresh``       — cache hit inside the soft TTL.
    - ``stale``       — served from cache, a background refresh was queued.
    - ``unavailable`` — the snapshot could not be loaded at all (cold fetch
      exceeded the fan-out deadline). ``rows`` is empty.

    ``lookup_decorations`` cannot express that last case: a failed fetch and
    an empty table both end up as a skipped ``None``, indistinguishable
    downstream. For *display* that conflation is harmless — the column
    renders blank either way. For a **post-merge filter** it is not: filtering
    `proofreading.status == clean` against a table that failed to load returns
    "no proofread cells exist", which is wrong rather than partial. Callers
    are expected to refuse a filter that references an ``unavailable`` table.
    """

    table: str
    #: The m:1 view — one record per root. Roots the source table carries
    #: several rows for are ABSENT here (see `ambiguous_root_count`),
    #: because there is no defensible way to pick one of them. A read-only
    #: view over the cached table (or a plain dict): read it with
    #: `columnar_lookup.lookup_records` for many roots at once.
    rows: Mapping[int, dict[str, Any]]
    columns: tuple[str, ...]
    status: Literal["fresh", "stale", "unavailable"]
    fetched_at: float | None
    #: Roots the source table is not m:1 over. They merge to blank, and
    #: without naming them a blank is indistinguishable from "this cell
    #: genuinely has no annotation" — which is what makes the merged column
    #: impossible to interpret. Derived from the full cached snapshot,
    #: which is why the cache keeps every row.
    #:
    #: The full set rather than a count, because the number worth showing a
    #: user is how many rows *they are looking at* are affected, not how
    #: many the whole table has. `aibs_metamodel_celltypes_v661` has ~1100
    #: table-wide at v1300; a given 20-row view may have none.
    ambiguous: frozenset[int] = frozenset()

    @property
    def ambiguous_root_count(self) -> int:
        """Table-wide count. Use the per-view intersection for disclosure."""
        return len(self.ambiguous)


def _snapshot_columns(rows: Mapping[int, dict[str, Any]]) -> tuple[str, ...]:
    """Union of value keys across a snapshot, in first-seen order.

    Computed once per table here so the merge loop never re-walks the
    snapshot (and for a columnar view, precomputed when the table was
    built — no walk at all). ``pt_position`` is excluded: it is smuggled
    through the soma path for spatial features and is not a user-facing
    column.
    """
    return tuple(c for c in lookup_columns(rows) if c != "pt_position")


def _build_snapshot(
    table: str,
    raw: Mapping[int, list[dict]] | None,
    *,
    status: Literal["fresh", "stale", "unavailable"],
    fetched_at: float | None,
) -> TableSnapshot:
    """Project a cached snapshot into the m:1 view plus its ambiguity count."""
    raw = raw or {}
    rows = unambiguous_rows(raw)
    return TableSnapshot(
        table=table,
        rows=rows,
        columns=_snapshot_columns(rows),
        status=status,
        fetched_at=fetched_at,
        ambiguous=frozenset(ambiguous_roots(raw)),
    )


def snapshot_decorations(
    *,
    client_factory,
    ds: str,
    mat_version: int | str | None,
    tables: Sequence[str],
) -> dict[str, TableSnapshot]:
    """Load whole-table decoration snapshots, reporting per-table status.

    Shares the cache with ``lookup_decorations`` — same
    ``cache_for("table", live)`` instance, same
    ``decoration_cache_key(ds, mat_version, table)``, so a table warmed by a
    ``/connectivity`` request is free here (and vice versa), at both L1 and
    the GCS L2 tier.

    Differs from the two existing readers in the ways the table-rows path
    needs:

    - vs ``lookup_decorations``: no ticket minting (the caller decides,
      because a ticket is unsound while a post-merge filter is active), no
      soma special-casing, no per-root record assembly — and crucially, a
      per-table ``status`` including ``unavailable``.
    - vs ``get_decoration_table_snapshot``: parallel rather than serial
      across tables (16 cold tables would otherwise serialize 16 full-table
      CAVE pulls with no deadline), and routed through ``load_cold`` so
      concurrent requests collapse under single-flight and L2 promotion
      preserves the original ``fetched_at``.
    """
    from .cache_accessors import decoration_cache_key
    from .decoration_tables import reject_disallowed_decoration_tables

    # Backstop for the request-boundary check — see lookup_decorations.
    reject_disallowed_decoration_tables(
        ds, list(tables), client_factory=client_factory
    )

    service = get_decoration_service()
    live = is_live(mat_version)
    cache = service.cache_for("table", live)

    out: dict[str, TableSnapshot] = {}
    cold: list[str] = []

    for table in tables:
        if not table:
            continue
        key = decoration_cache_key(ds, mat_version, table)
        entry = cache.get_full(key)
        if entry is None:
            cold.append(table)
            continue
        data, freshness, fetched_at = entry
        rows = data or {}
        if freshness == "stale":
            # Default-arg capture on every referenced name. The loop
            # variable rebinding otherwise poisons in-flight closures —
            # the late-binding bug `tests/test_revalidation_closure_binding.py`
            # exists to catch.
            def _refresh_snapshot(
                _service=service,
                _cf=client_factory,
                _table=table,
                _mv=mat_version,
                _ds=ds,
            ):
                _service.refresh_cache(
                    kind="table",
                    ds=_ds,
                    mat_version=_mv,
                    table=_table,
                    client=_cf(),
                )

            service.executor.submit(("table", key), _refresh_snapshot)
        out[table] = _build_snapshot(
            table,
            rows,
            status="stale" if freshness == "stale" else "fresh",
            fetched_at=fetched_at,
        )

    if cold:
        # Workers can't reach `flask.g`; without these captures their
        # `decoration_query[*]` timings vanish and live queries fall back to
        # `now()`, breaking per-request consistency.
        from .request_context import capture_request_context

        ctx = capture_request_context()
        pool = _cold_fetch_pool()
        futures: dict = {}
        try:
            for table in cold:
                futures[
                    pool.submit(
                        service.load_cold,
                        kind="table",
                        ds=ds,
                        mat_version=mat_version,
                        table=table,
                        client=client_factory(),
                        timestamp=ctx.timestamp,
                        stages=ctx.stages,
                    )
                ] = table
            # One shared deadline across the fan-out: the jobs run
            # concurrently, so a per-future timeout would let N tables stack
            # N x the budget.
            deadline = time.monotonic() + _COLD_FETCH_TIMEOUT_SECONDS
            for fut, table in futures.items():
                try:
                    rows = fut.result(timeout=max(0.0, deadline - time.monotonic())) or {}
                except FutureTimeoutError:
                    # Reuses the existing event name so current dashboards
                    # catch it. Reported as `unavailable` rather than empty,
                    # which is the whole point of this function.
                    logger.warning(
                        "decoration_cold_fetch_timeout",
                        extra={
                            "datastack": ds,
                            "mat_version": mat_version,
                            "kind": "table",
                            "table": table,
                            "timeout_s": _COLD_FETCH_TIMEOUT_SECONDS,
                        },
                    )
                    out[table] = TableSnapshot(
                        table=table, rows={}, columns=(),
                        status="unavailable", fetched_at=None,
                    )
                    continue
                # Any other exception propagates: a transport failure should
                # be classified by the endpoint's `raise_upstream_or_502`,
                # not silently degraded to an empty column.
                #
                # Read `fetched_at` back from the cache `load_cold` just
                # populated rather than stamping `now()`: an L2 promotion
                # preserves the original CAVE query time, and freshness has
                # to reflect that, not the GCS read time.
                written = cache.get_full(decoration_cache_key(ds, mat_version, table))
                out[table] = _build_snapshot(
                    table,
                    rows,
                    status="fresh",
                    fetched_at=written[2] if written is not None else None,
                )
        finally:
            # Shared pool — never shut down from a request. Cancel only what
            # has not started; a running job finishes and warms the cache.
            for fut in futures:
                fut.cancel()

    return out


def lookup_decorations(
    *,
    client_factory,  # () -> CAVEclient (captures auth + datastack + mv)
    ds: str,
    mat_version: int | str | None,
    soma_table: str | None,
    soma_root_id_column: str,
    root_ids: list[int],
    decoration_tables: list[str] | None = None,
) -> tuple[dict[int, dict], list[dict], dict[str, Any] | None]:
    """Resolve num_soma + decoration-table values for `root_ids`. Returns
    `(lookup, revalidation)`.

    `lookup` is `{root_id: {col: val, ...}}` populated from cache (fresh or
    stale). `revalidation` is None on full-fresh hit; otherwise carries
    `{pending_root_ids, ticket_id, poll_url}` and a background refresh has
    been queued. If the cache had no usable hit (cold or past hard TTL) the
    underlying fetcher runs synchronously here so the response is correct,
    just slower.

    Cell-type tables flow through `decoration_tables` like any other
    annotation source — they no longer get a dedicated cache slot or code
    path.

    **Ticket readiness.** When anything was served stale, the returned
    ticket records the `fetched_at` of each stale entry *as served*, and
    a poll reports `ready` once that entry's `fetched_at` is strictly
    newer. Recording the served timestamp (rather than a mint-time
    watermark) is what makes the ticket immune to a refresh that lands
    before minting — including one an earlier request started, which
    `RevalidationExecutor.submit` dedups against. See
    :meth:`DecorationService.mint_ticket`.
    """
    from .cache_accessors import decoration_cache_key
    from .decoration_tables import reject_disallowed_decoration_tables

    # Backstop for the request-boundary check (see decoration_tables.py).
    # Passing the client factory lets it warm the datastack-info cache, so
    # the implicit synapse-table entry holds even on a pod's first request.
    reject_disallowed_decoration_tables(
        ds, decoration_tables, client_factory=client_factory
    )

    # Captured before any cache read or background submit. Used only for
    # the ticket's `expired` deadline; readiness compares against the
    # per-source served timestamps below.
    minted_at = time.time()

    service = get_decoration_service()
    live = is_live(mat_version)
    has_stale = False
    # Track *which* sources were stale, and the `fetched_at` we served for
    # each, so the poll ticket waits only on the caches that actually have
    # a background refresh in flight — and knows what "newer" means.
    soma_served_at: float | None = None
    table_served_at: dict[str, float] = {}

    # `soma_lookup[root_id] = {"num_soma": int, "cell_id"?: str}` — cell_id only
    # present when the root has a single row in the soma table.
    soma_lookup: Mapping[int, dict[str, Any]] | None = None

    # First pass: read caches synchronously. Decide which need a synchronous
    # cold fetch (no cache or hard-expired) vs an async revalidation (stale).
    # Cache keys are built via `decoration_cache_key` so reads here match
    # writes performed by `refresh_cache` / `poll_ticket` — the alias is
    # applied in one place. The original `ds` is still used for non-cache
    # concerns (cell-id back-population, log lines, ticket bookkeeping).
    cold_jobs: list[tuple[str, str]] = []  # (kind, table)

    # Snapshot fetched_at timestamp captured for the live-mode delta
    # fill-in below. Stays None for materialized mode (no delta path).
    soma_snapshot_time: float | None = None

    if soma_table:
        soma_cache = service.cache_for("num_soma", live)
        soma_key = decoration_cache_key(ds, mat_version, soma_table)
        entry = soma_cache.get_full(soma_key)
        if entry is None:
            cold_jobs.append(("num_soma", soma_table))
        else:
            soma_lookup, freshness, soma_snapshot_time = entry
            if freshness == "stale":
                has_stale = True
                soma_served_at = soma_snapshot_time

                def _refresh_soma(
                    _service=service,
                    _cf=client_factory,
                    _table=soma_table,
                    _mv=mat_version,
                    _col=soma_root_id_column,
                    _ds=ds,
                ):
                    _service.refresh_cache(
                        kind="num_soma",
                        ds=_ds,
                        mat_version=_mv,
                        table=_table,
                        client=_cf(),
                        soma_root_id_column=_col,
                    )

                service.executor.submit(("num_soma", soma_key), _refresh_soma)

    # Per-table decorations. Each requested table fetches once, indexed
    # by root_id; columns merge onto partner records on the served-record loop
    # below. `table_lookups[table]` = {root_id: {col: value}} or None when cold.
    # Cell-type tables flow through here just like any other annotation
    # source — there's no longer a dedicated cell-type code path.
    table_lookups: dict[str, Mapping[int, dict] | None] = {}
    table_snapshot_times: dict[str, float] = {}
    for tbl in decoration_tables or []:
        if not tbl or tbl == soma_table:
            # Skip empty / soma-table dupe (soma has its own dedicated path
            # because of the per-cell aggregation; everything else is generic).
            continue
        tcache = service.cache_for("table", live)
        tkey = decoration_cache_key(ds, mat_version, tbl)
        entry = tcache.get_full(tkey)
        if entry is None:
            cold_jobs.append(("table", tbl))
            table_lookups[tbl] = None  # populated by the cold-fetch loop below
        else:
            data, freshness, table_snapshot_times[tbl] = entry
            table_lookups[tbl] = unambiguous_rows(data or {})
            if freshness == "stale":
                has_stale = True
                table_served_at[tbl] = table_snapshot_times[tbl]

                def _refresh_table(
                    _service=service,
                    _cf=client_factory,
                    _table=tbl,
                    _mv=mat_version,
                    _ds=ds,
                ):
                    _service.refresh_cache(
                        kind="table",
                        ds=_ds,
                        mat_version=_mv,
                        table=_table,
                        client=_cf(),
                    )

                service.executor.submit(("table", tkey), _refresh_table)

    # Parallelize cold fetches: they don't depend on each other, and the cell-type
    # table + soma table are usually the slowest two CAVE calls in a request.
    if cold_jobs:
        # `capture_request_context` snapshots the request thread's
        # timing-stages dict + pinned consistency timestamp; workers
        # can't reach `flask.g`, and without these explicit captures
        # their `decoration_query[*]` timings get silently dropped AND
        # their live_queries fall back to `now()` — which would break
        # the per-request consistency we're enforcing.
        from .request_context import capture_request_context

        ctx = capture_request_context()
        # One app-owned pool (`dcv_cold_fetch_pool`, 8 workers) rather
        # than a per-request one: a burst on a cold pod used to spawn 8
        # threads *per request* with no global ceiling. Requests that
        # collide on the same (ds, mv, table) now also collapse inside
        # `load_cold`'s single-flight, so the pool sees one job, not N.
        #
        # Futures are abandoned (not joined) on timeout — the same
        # reasoning as before: waiting on a wedged CAVE call is exactly
        # what the per-fan-out deadline exists to escape. The shared pool
        # is never shut down here; the orphaned job finishes or dies with
        # the process, and its cache write still lands if it returns.
        pool = _cold_fetch_pool()
        futures: dict = {}
        try:
            for kind, table in cold_jobs:
                # load_cold does the fetch + cache.set + (soma) cell-id
                # back-population under single-flight; the cold path just
                # needs the returned value to populate the request's
                # served records.
                futures[
                    pool.submit(
                        service.load_cold,
                        kind=kind,
                        ds=ds,
                        mat_version=mat_version,
                        table=table,
                        client=client_factory(),
                        soma_root_id_column=soma_root_id_column,
                        timestamp=ctx.timestamp,
                        stages=ctx.stages,
                    )
                ] = (kind, table)
            deadline = time.monotonic() + _COLD_FETCH_TIMEOUT_SECONDS
            for fut, (kind, table) in futures.items():
                try:
                    # One shared deadline across the fan-out: the jobs run
                    # concurrently, so a per-future timeout would let N
                    # tables stack N × the budget.
                    result = fut.result(
                        timeout=max(0.0, deadline - time.monotonic())
                    )
                except FutureTimeoutError:
                    # Treat as a miss for this request rather than failing
                    # the whole bundle: the other decorations are still
                    # useful, and the next request re-tries the fetch.
                    # WARNING with the request id attached (by the
                    # observability filter): a user reporting "the cell
                    # type column was blank" is joined to this line by
                    # the id in the error/`X-Request-Id` they saw.
                    logger.warning(
                        "decoration_cold_fetch_timeout",
                        extra={
                            "datastack": ds,
                            "mat_version": mat_version,
                            "kind": kind,
                            "table": table,
                            "timeout_s": _COLD_FETCH_TIMEOUT_SECONDS,
                        },
                    )
                    continue
                if kind == "num_soma":
                    soma_lookup = result
                else:
                    table_lookups[table] = unambiguous_rows(result or {})
        finally:
            # Shared pool — never shut down from a request. Cancel only
            # what has not started; a running job is left to finish and
            # populate the cache for the next request.
            for fut in futures:
                fut.cancel()

    # Live-mode delta fill-in. For warm-cache hits (where snapshot_time
    # is set), check the chunkedgraph delta between snapshot and the
    # request's pinned timestamp. Any partner that's a "new root" since
    # the snapshot — or that's missing from the snapshot entirely —
    # gets a targeted CAVE fetch overlaid on top.
    #
    # Cold-fetched lookups skip this: their snapshot_time stays None
    # since we just populated the cache at request time, so there's
    # no staleness to fill in.
    #
    # Materialized mode: skipped entirely (snapshot_time stays None
    # because we don't read get_full's third value into anything for
    # mat-mode purposes; live=False short-circuits below regardless).
    if live and root_ids:
        from .request_context import capture_request_context

        ctx = capture_request_context()
        if ctx.timestamp is not None:
            client_for_delta = client_factory()  # one client; reused across tables

            if (
                soma_lookup is not None
                and soma_snapshot_time is not None
                and soma_table
            ):
                soma_lookup = _apply_live_delta(
                    snapshot=soma_lookup,
                    snapshot_time=soma_snapshot_time,
                    partner_ids=root_ids,
                    target_time=ctx.timestamp,
                    client=client_for_delta,
                    fetcher=lambda root_ids, *, timestamp, stages: (
                        _fetch_num_soma_table_filtered(
                            client_for_delta,
                            soma_table,
                            mat_version,
                            root_ids,
                            soma_root_id_column=soma_root_id_column,
                            stages=stages,
                            timestamp=timestamp,
                        )
                    ),
                    request_stages=ctx.stages,
                )
            for tbl, snap_time in table_snapshot_times.items():
                snap = table_lookups.get(tbl)
                if snap is None or snap_time is None:
                    continue
                # Capture `tbl` in the lambda's default arg to avoid the
                # late-binding closure trap (see CLAUDE.md SWR pitfall
                # callout — same shape, different surface).
                table_lookups[tbl] = _apply_live_delta(
                    snapshot=snap,
                    snapshot_time=snap_time,
                    partner_ids=root_ids,
                    target_time=ctx.timestamp,
                    client=client_for_delta,
                    # `_apply_live_delta` overlays fetcher output onto an
                    # m:1 snapshot, so the fetcher's list-valued result is
                    # projected the same way.
                    fetcher=lambda root_ids, *, timestamp, stages, _tbl=tbl: (
                        unambiguous_rows(
                            _fetch_decoration_table_filtered(
                                client_for_delta,
                                _tbl,
                                mat_version,
                                root_ids,
                                stages=stages,
                                timestamp=timestamp,
                            )
                        )
                    ),
                    request_stages=ctx.stages,
                )

    # Pull records for just the requested roots, one vectorized read per
    # source. The cached tables are whole-table columnar objects; asking
    # them root by root is fine, but batching is what keeps a 10k-partner
    # request cheap.
    wanted = [int(rid) for rid in root_ids]
    soma_recs = (
        lookup_records(soma_lookup, wanted) if soma_lookup is not None else None
    )
    table_recs = {
        tbl: lookup_records(tbl_data, wanted)
        for tbl, tbl_data in table_lookups.items()
        if tbl_data is not None
    }

    served: dict[int, dict[str, Any]] = {}
    for rid in wanted:
        rec: dict[str, Any] = {}
        if soma_recs is not None:
            soma_rec = soma_recs.get(rid) or {}
            rec["num_soma"] = int(soma_rec.get("num_soma", 0))
            if "cell_id" in soma_rec:
                rec["cell_id"] = soma_rec["cell_id"]
            # `pt_position` is forwarded so downstream (spatial features in
            # connectivity_bundle) can read it without re-fetching the soma
            # table. The bundle assembler strips it before serializing — it's
            # internal scaffolding, not a SPA-rendered column.
            if "pt_position" in soma_rec:
                rec["pt_position"] = soma_rec["pt_position"]
        # Per-table columns get a `<table>.<col>` namespace so two
        # tables that both expose `cell_type` (or anything else) coexist
        # cleanly. The SPA renders the dot-prefix as a group header above
        # the column.
        for tbl, recs in table_recs.items():
            extra = recs.get(rid)
            if not extra:
                continue
            for k, v in extra.items():
                rec[f"{tbl}.{k}"] = v
        if rec:
            served[rid] = rec

    # Groups metadata: each entry describes a logical group of columns the
    # frontend can render under a shared header. The soma group is
    # special-cased (per-cell aggregation produces flat `num_soma` /
    # `cell_id` columns); every other annotation table contributes a
    # namespaced group.
    groups: list[dict] = []
    if soma_lookup is not None:
        soma_cols = ["num_soma"]
        # cell_id is sparse (only single-soma roots); include it in the group
        # if any served record has one so the column shows up in the table.
        if any("cell_id" in (rec or {}) for rec in served.values()):
            soma_cols.append("cell_id")
        groups.append(
            {
                "name": soma_table or "soma",
                "kind": "soma",
                "columns": soma_cols,
            }
        )
    for tbl, tbl_data in table_lookups.items():
        if not tbl_data:
            continue
        # Every column any record in the (m:1) table carries — the whole
        # table, not just the served roots, so the group is stable across
        # views. Precomputed on a columnar view; no record walk.
        bare_cols = set(lookup_columns(tbl_data))
        if bare_cols:
            groups.append(
                {
                    "name": tbl,
                    "kind": "table",
                    "columns": [f"{tbl}.{c}" for c in sorted(bare_cols)],
                }
            )

    revalidation: dict[str, Any] | None = None
    if has_stale and served:
        ticket_id = service.mint_ticket(
            ds=ds,
            mat_version=mat_version,
            soma_table=soma_table,
            served=served,
            soma_included=soma_lookup is not None,
            soma_served_at=soma_served_at,
            table_served_at=table_served_at,
            minted_at=minted_at,
        )
        # On the request's timing line: a slow request that also minted a
        # ticket was served stale decorations and is waiting on a
        # background refresh — a different story from a slow request that
        # actually paid the CAVE round-trip.
        log_context(ticket_minted=True, ticket_id=ticket_id)
        revalidation = {
            "ticket_id": ticket_id,
            "pending_root_ids": list(served.keys()),
            "poll_url": f"/api/v1/decorations/poll?ticket={ticket_id}",
        }
    return served, groups, revalidation
