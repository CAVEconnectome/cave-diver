"""Cell-id ↔ root-id lookup.

A cell id is a persistent identifier (typically a nucleus row id) that survives
proofreading splits/merges. Root ids do not. To go between them we follow the
pattern from `ceesem/cortical-tools` (common.py + microns_public.py):

  cell_id → root_id  (forward)
    Query a CAVE resource (`cell_id_lookup`) keyed on `id`.
    - In materialized mode the view's `pt_root_id` is what we want.
    - In live mode we resolve `pt_supervoxel_id` → current root via the
      chunkedgraph (the view itself doesn't update with edits).

  root_id → cell_id  (reverse)
    Query a `main_table` keyed on `pt_root_id`. Drop ambiguous rows where the
    root id appears more than once (those aren't safely a single cell id).
    Try `alt_tables` for any root ids the main table missed (split/merge edge
    cases the dataset operator chose to cover). Each alt table is expected to
    expose `pt_ref_root_id` + `target_id` columns; we rename to the main-table
    schema before merging.

Datastacks without these resources omit the config keys; the corresponding
endpoint refuses with 422 and the SPA hides the cell-id input.

Caching strategy
----------------
The mapping for a *frozen* materialization version is a finite, immutable
universe — typically tens of thousands of (cell_id, root_id) pairs. Caching
per-cell would force a CAVE roundtrip every time a request touches a
cell_id we haven't seen yet, even though the universe itself never
changes within a mat_version. So:

- **Materialized forward (cell → root)**: a per-(ds, mat_version)
  "universe" cache. First miss fetches the *whole* lookup view and builds
  a :class:`CellUniverse` — three columnar
  :class:`~.columnar_lookup.IntKeyLookup` maps (sorted int64 keys +
  ``np.searchsorted``), a few MB where the dicts it replaced were tens —
  and that one entry serves every forward lookup at that mat_version.
  Root-side lookups at the same mat_version read the universe's inverse
  map directly; nothing is copied out of it.

- **Live forward (cell → root)**: per-cell TTLCache with short TTL.
  Live mode drifts as proofreading lands, and the universe at a given
  request timestamp isn't materialized — caching it would either be
  wrong (drift past the snapshot) or wasteful (re-fetch the whole view
  every few minutes). Per-cell with a short TTL keeps the size + cost
  small while honoring the moving target.

- **Reverse (root → cell)**: per-root TTLCache, long TTL. ``root_id →
  cell_id`` is invariant once known (a root id is a frozen identifier). Holds
  only roots a request actually asked about: CAVE answers, plus hits
  promoted from the universe or a cached soma table. The universe used
  to be bulk-copied in on every load — a second, dict-shaped copy of the
  whole table, outside the memory budget, into a cache smaller than it.

  A materialized soma table already cached by the decoration service is
  also consulted, read-only and L1-only (see :func:`_soma_root_to_cell`).
  It used to be bulk-copied into the per-root cache on every soma fetch —
  a second copy of a whole table, outside the memory budget, into a cache
  smaller than the table.
"""

import datetime as _dt
import logging
import threading
import warnings
from dataclasses import dataclass, field
from typing import Iterable

import numpy as np
from cachetools import TTLCache

from ..errors import ApiError
from .columnar_lookup import IntKeyLookup, RowIndex
from .keys import is_live
from .query_runner import run_query
from .request_state import current_timestamp
from .swr import ImmutableCache

logger = logging.getLogger("cdv.cell_id")


def _lookup_query_factory(client, name: str, kind: str, **filters):
    """Build the CAVE query factory for a cell-id forward-lookup resource.

    CAVE distinguishes views from tables at the API level —
    ``client.materialize.views[name]()`` and
    ``client.materialize.tables[name]()`` return query factories of the
    same shape but come from different accessors. The downstream
    ``.query(...)`` call is identical for either.

    ``kind`` is ``"view"`` or ``"table"`` (matches the literal returned
    by ``DatastackConfig.cell_id_lookup_resource()``). Any keyword
    filters (e.g. ``id=[...]``) pass through to the factory call.
    """
    if kind == "view":
        accessor = client.materialize.views
    elif kind == "table":
        accessor = client.materialize.tables
    else:
        raise ValueError(f"unknown cell_id lookup kind: {kind!r}")
    try:
        factory = accessor[name]
    except (AttributeError, KeyError) as exc:
        # caveclient's accessors resolve a name with getattr, so a resource
        # the datastack does not have surfaces as a bare AttributeError,
        # which the endpoint would report as "CAVE request failed". It is a
        # config error, not an upstream one: say which name is wrong.
        raise ApiError(
            500,
            "cell_id_lookup_misconfigured",
            f"The cell-id lookup {kind} {name!r} does not exist in this datastack.",
            hint="Fix cell_id_lookup.name (and kind) in the datastack config.",
            details={"kind": kind, "name": name},
        ) from exc
    return factory(**filters)


# ----- caches -----------------------------------------------------------------

# Universe cache: (datastack, mat_version, view) → CellUniverse. One entry
# per frozen materialization, holding the full {cell_id ↔ root_id} mapping
# from the lookup view.
#
# Production path: `dcv_cell_id_universe_cache` on `app.extensions` — a
# LayeredImmutableCache shared across all pods + users via
# GCS L2 (see `_init_l2_immutable_caches`). First request pays the CAVE
# fetch; everyone after gets the universe from L1 (this pod) or L2 (any
# pod's previous fetch). Mat_versions are frozen, so entries never go
# stale.
#
# Fallback path: this module-level ImmutableCache is used when there's
# no active Flask request context (tools/scripts, tests). Inside the
# memory budget like every other whole-table cache, and its
# `get_or_fetch` single-flights the multi-second cold fetch.
_universe_mat: ImmutableCache = ImmutableCache(maxsize=64)

# Root → cell is invariant per-(ds, root_id) once known. Per-root
# entries for roots requests asked about (CAVE answers, plus universe /
# soma hits promoted on read) — never a bulk copy of a table.
#
# Deliberately a raw TTLCache, outside the memory budget: entries are
# ~150 bytes and the count bound (100k) caps it near 15 MB; per-entry
# budget bookkeeping would cost about as much as the entries.
_ROOT_TO_CELL_TTL = 7 * 24 * 3600
_root_to_cell: TTLCache = TTLCache(maxsize=100_000, ttl=_ROOT_TO_CELL_TTL)

# Live mode keeps per-cell entries with a short TTL because the universe
# is moving. Bumping to per-universe would force a 94k-row refetch
# every TTL window even when the user only cares about a handful of
# cells. Outside the budget for the same reason as `_root_to_cell`.
_CELL_TO_ROOT_LIVE_TTL = 5 * 60
_cell_to_root_live: TTLCache = TTLCache(maxsize=10_000, ttl=_CELL_TO_ROOT_LIVE_TTL)

_lock = threading.Lock()


@dataclass(frozen=True)
class CellUniverse:
    """Materialized cell_id ↔ root_id mapping for one (datastack,
    mat_version), as three columnar int-keyed maps. Each reads like the
    ``dict`` it replaced (``get``, ``in``, ``[]``, iteration order,
    equality) and adds a vectorized ``get_many``.

    ``cell_to_root`` is dense (every row of the lookup view; a repeated
    cell id keeps its last row, as dict assignment did). Values are
    ``None`` when a cell's view row exists but its root has rolled over
    to 0 (genuinely missing root_id).

    ``root_to_cell`` is built from the same data, skipping root 0. A
    root on more than one row is ambiguous and maps to ``None`` so
    callers see the collision rather than one arbitrary cell_id. The
    main+alt-tables path in :func:`root_ids_to_cell_ids` still handles
    root_ids that aren't in the lookup view at all.

    ``cell_to_pos`` is the nucleus position (``pt_position`` from the
    lookup view) in micrometers, as a ``(x, y, z)`` tuple. Same key set
    as ``cell_to_root`` (and the same key arrays, shared); ``None`` when
    the row's position is missing/malformed; empty when the view has no
    ``pt_position`` column.

    Plain ``dict`` arguments are converted on construction (fixtures and
    tests build small universes that way). ``nbytes`` counts shared
    arrays once, so the memory budget sizes the entry accurately.
    """

    cell_to_root: IntKeyLookup
    root_to_cell: IntKeyLookup
    cell_to_pos: IntKeyLookup = field(default_factory=lambda: IntKeyLookup.empty(3))

    def __post_init__(self) -> None:
        for name in ("cell_to_root", "root_to_cell", "cell_to_pos"):
            value = getattr(self, name)
            if not isinstance(value, IntKeyLookup):
                object.__setattr__(self, name, IntKeyLookup.from_mapping(value))
        arrays: dict[int, np.ndarray] = {}
        for lookup in (self.cell_to_root, self.root_to_cell, self.cell_to_pos):
            for arr in lookup.arrays_owned():
                arrays[id(arr)] = arr
        object.__setattr__(
            self, "nbytes", int(sum(a.nbytes for a in arrays.values()) + 1024)
        )

    @classmethod
    def from_frame(cls, df, cell_id_column: str) -> "CellUniverse":
        """Build from the lookup view's frame. Same answers, ordering and
        failure modes (the same ``astype("int64")`` conversions, so a
        missing id/root raises exactly as before) as the per-row dict
        loop this replaced — pinned by ``tests/test_cell_universe.py``.
        """
        if df.empty:
            return cls(
                cell_to_root=IntKeyLookup.empty(),
                root_to_cell=IntKeyLookup.empty(),
                cell_to_pos=IntKeyLookup.empty(3),
            )
        cids = df[cell_id_column].astype("int64").to_numpy()
        rids = df["pt_root_id"].astype("int64").to_numpy()

        cell_index = RowIndex(cids)
        cell_to_root = IntKeyLookup.from_rows(cids, rids, rids != 0, index=cell_index)

        nonzero = rids != 0
        root_index = RowIndex(rids[nonzero])
        root_to_cell = IntKeyLookup(
            root_index.uniq,
            root_index.order,
            cids[nonzero][root_index.last],
            root_index.counts == 1,
        )

        if "pt_position" in df.columns:
            pos, has_pos = _parse_positions(df["pt_position"])
            cell_to_pos = IntKeyLookup.from_rows(cids, pos, has_pos, index=cell_index)
        else:
            cell_to_pos = IntKeyLookup.empty(3)
        return cls(
            cell_to_root=cell_to_root,
            root_to_cell=root_to_cell,
            cell_to_pos=cell_to_pos,
        )


def _parse_positions(series) -> tuple[np.ndarray, np.ndarray]:
    """``(n, 3)`` float64 positions plus a has-position mask.

    The per-row rule: a value that is ``None``, has no ``__len__``, has
    fewer than 3 items, or whose first three items don't all ``float()``
    is no position. The common case — every row a 3-vector of numbers —
    is converted in one numpy call; anything else (a ragged or null row
    anywhere) falls back to the rule row by row.
    """
    items = list(series)
    n = len(items)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            arr = np.array(items, dtype=np.float64)
        if arr.shape == (n, 3):
            return arr, np.ones(n, dtype=bool)
    except Exception:
        pass
    arr = np.zeros((n, 3), dtype=np.float64)
    has = np.zeros(n, dtype=bool)
    for i, pos in enumerate(items):
        if pos is None or not hasattr(pos, "__len__") or len(pos) < 3:
            continue
        try:
            arr[i] = (float(pos[0]), float(pos[1]), float(pos[2]))
        except (TypeError, ValueError):
            continue
        has[i] = True
    return arr, has


def clear_caches() -> None:
    """Test/admin entry point. The TTLs are otherwise self-managing."""
    _universe_mat.clear()
    with _lock:
        _root_to_cell.clear()
        _cell_to_root_live.clear()


def _get_universe(
    *,
    client,
    view: str,
    kind: str,
    datastack: str,
    mat_version: int,
    cell_id_column: str = "id",
) -> CellUniverse:
    """Return the cached universe for ``(datastack, mat_version, view, kind, cell_id_column)``,
    fetching it if necessary.

    Lookup order:
      1. App L1 + L2 cache (`dcv_cell_id_universe_cache`) — production
         path, shared across all pods + users via GCS.
      2. Module-level TTLCache — fallback for tools/tests with no Flask
         app context.

    First-miss path: queries the entire lookup view (no filter on the
    cell_id column) and builds the columnar universe indexed by
    ``cell_id_column``.

    The first-miss fetch is single-flighted: it's a multi-second CAVE
    query over the entire view, and concurrent misses on the same key
    (a cold pod under load, or several tabs opening at once) would
    otherwise each run their own copy.
    """
    # Cache key for the app cache. Includes `view` so different lookup
    # views (a future second namespace per datastack) get distinct
    # entries. Use `cache_datastack` so two datastacks pointing at the
    # same underlying data share entries. The `v3` suffix invalidates
    # the pre-configurable-column entries (which all indexed by `"id"`
    # literally) so an operator who promotes their YAML to a
    # non-default column doesn't read a stale `id`-keyed universe.
    # `cell_id_column` is part of the key so two datastacks pointing at
    # the same view but indexing different columns stay isolated.
    from .cache_accessors import cell_id_universe_cache_key

    app_cache = _app_universe_cache()
    app_key = cell_id_universe_cache_key(
        datastack,
        mat_version,
        view,
        kind,
        cell_id_column,
    )

    # Fallback: module-level cache, used when there's no Flask context.
    fallback_key = (datastack, int(mat_version), view, kind, cell_id_column, "v3")

    def fetch() -> CellUniverse:
        return _fetch_universe(
            client=client, view=view, kind=kind, cell_id_column=cell_id_column
        )

    # `get_or_fetch` folds the hit check, the L2 consult (app cache) and
    # the cold fetch into one single-flighted call: the whole lookup view
    # is a multi-second CAVE query, and concurrent misses must not each
    # run their own copy of it.
    if app_cache is not None:
        return app_cache.get_or_fetch(app_key, fetch)
    return _universe_mat.get_or_fetch(fallback_key, fetch)


def _fetch_universe(
    *,
    client,
    view: str,
    kind: str,
    cell_id_column: str,
) -> CellUniverse:
    """Query the whole lookup view and build the :class:`CellUniverse`.

    Caller owns storage — this is the ``fetch`` half of a single-flighted
    ``get_or_fetch``, so it writes no cache at all (in particular, it no
    longer copies the reverse map into ``_root_to_cell``).
    """
    # Materialized views don't support ``live_query`` and the lookup view
    # is small (low-six-digits of rows for minnie65 scale; we've never
    # seen a deployment where it pushes CAVE pagination), so a no-filter
    # query is correct + efficient.
    #
    # `desired_resolution=[1000, 1000, 1000]` asks CAVE to return
    # `pt_position` in micrometer units. That puts nucleus positions on
    # the same scale as the parquet's `soma_depth_y` (also in µm) so
    # users can plot nucleus.y vs soma_depth_y and have the axes
    # comparable. Cell ID and root ID values are independent of
    # `desired_resolution`.
    qf = _lookup_query_factory(client, view, kind)
    df = qf.query(split_positions=False, desired_resolution=[1000, 1000, 1000])
    return CellUniverse.from_frame(df, cell_id_column)


def _app_universe_cache():
    """Return the app-extension universe cache, or None when there's
    no active Flask app context (tools/tests run module-level)."""
    try:
        from flask import current_app, has_app_context
    except ImportError:  # pragma: no cover — flask is a hard dep
        return None
    if not has_app_context():
        return None
    return current_app.extensions.get("dcv_cell_id_universe_cache")


def _cached_universe_for_reverse_lookup(
    *, cfg, datastack: str, mat_version: int
) -> CellUniverse | None:
    """Read an already-cached materialized universe without fetching CAVE.

    The key must be built exactly as :func:`_get_universe` builds it —
    the full lookup identity ``(ds, mv, view, kind, cell_id_column)`` via
    the shared key builder, or the ``"v3"``-suffixed module fallback. A
    reverse lookup keyed on anything shorter silently never hits.
    """
    resolved = cfg.cell_id_lookup_resource()
    if resolved is None:
        return None
    view, lookup_kind, cell_id_column = resolved

    from .cache_accessors import cell_id_universe_cache_key

    app_cache = _app_universe_cache()
    if app_cache is not None:
        key = cell_id_universe_cache_key(
            datastack,
            int(mat_version),
            view,
            lookup_kind,
            cell_id_column,
        )
        hit = app_cache.get(key)
        return hit[0] if hit is not None else None

    fallback_key = (
        datastack,
        int(mat_version),
        view,
        lookup_kind,
        cell_id_column,
        "v3",
    )
    hit = _universe_mat.get(fallback_key)
    return hit[0] if hit is not None else None


_SENTINEL = object()


def _soma_root_to_cell(datastack: str, root_ids: list[int]) -> dict[int, int | None]:
    """root → cell_id from materialized soma tables already in the
    decoration service's L1 cache. Never fetches; ``{}`` outside an app
    context or when no soma table for ``datastack`` is cached.

    Pairs are mat-version-invariant (a root id is frozen), so any cached
    materialization of the soma table answers — the same scope the old
    bulk copy into ``_root_to_cell`` had.
    """
    try:
        from flask import current_app, has_app_context
    except ImportError:  # pragma: no cover — flask is a hard dep
        return {}
    if not has_app_context():
        return {}
    service = current_app.extensions.get("dcv_decoration")
    if service is None:
        return {}
    return service.soma_cell_ids_from_l1(datastack, root_ids)


def cell_ids_to_root_ids(
    *,
    client,
    cfg,  # DatastackConfig
    mat_version: int | str | None,
    datastack: str,
    cell_ids: Iterable[int],
) -> dict[int, int | None]:
    """Resolve cell ids → current root ids. Unmapped → None.

    Materialized mode: routes through the per-(ds, mv) universe cache.
    First miss fetches the whole lookup view; subsequent calls (any
    cell_id at the same ds+mv) are one vectorized search.

    Live mode: per-cell TTLCache with short TTL. The universe is moving;
    a per-universe cache would either drift or thrash. Each missed
    cell_id is queried individually-batched against the view, then
    supervoxels resolved to current roots via the chunkedgraph.
    """
    resolved = cfg.cell_id_lookup_resource()
    if resolved is None:
        raise ValueError(
            "This datastack has no cell_id forward lookup configured — set "
            "a `cell_id_lookup: {kind, name}` block in the datastack YAML."
        )
    view, lookup_kind, cell_id_column = resolved
    cell_ids = [int(x) for x in cell_ids]
    if not cell_ids:
        return {}

    live = is_live(mat_version)

    if not live:
        # Materialized: universe-cache path.
        universe = _get_universe(
            client=client,
            view=view,
            kind=lookup_kind,
            datastack=datastack,
            mat_version=int(mat_version),
            cell_id_column=cell_id_column,
        )
        # Cells outside the universe simply weren't in the view —
        # represent as None to keep the wire shape uniform with the
        # legacy implementation.
        return dict(zip(cell_ids, universe.cell_to_root.get_many(cell_ids)))

    # Live mode: per-cell TTLCache with short TTL.
    out: dict[int, int | None] = {}
    misses: list[int] = []
    with _lock:
        for cid in cell_ids:
            hit = _cell_to_root_live.get((datastack, cid), _SENTINEL)
            if hit is _SENTINEL:
                misses.append(cid)
            else:
                out[cid] = hit

    if not misses:
        return out

    qf = _lookup_query_factory(client, view, lookup_kind, **{cell_id_column: misses})
    df = qf.query(split_positions=False)

    if not df.empty:
        # Live mode: the view's pt_root_id is at-mat-version; resolve
        # supervoxels to current roots via the chunkedgraph at the
        # request's pinned consistency timestamp so this matches synapse
        # / soma / decoration reads done in the same request.
        ts = current_timestamp() or _dt.datetime.now(_dt.timezone.utc)
        sv_ids = df["pt_supervoxel_id"].astype("int64").tolist()
        roots = client.chunkedgraph.get_roots(sv_ids, timestamp=ts)
        df = df.assign(pt_root_id=roots)

    indexed = df.set_index(cell_id_column) if not df.empty else df
    fresh: dict[int, int | None] = {}
    for cid in misses:
        if not df.empty and cid in indexed.index:
            r = indexed.at[cid, "pt_root_id"]
            fresh[cid] = int(r) if r and int(r) != 0 else None
        else:
            fresh[cid] = None

    with _lock:
        for cid, rid in fresh.items():
            _cell_to_root_live[(datastack, cid)] = rid
            if rid is not None:
                _root_to_cell[(datastack, rid)] = cid

    out.update(fresh)
    return out


def cell_ids_to_positions(
    *,
    client,
    cfg,
    mat_version: int | str | None,
    datastack: str,
    cell_ids: Iterable[int],
) -> dict[int, tuple[float, float, float] | None]:
    """Resolve cell_ids → nucleus positions (µm) at a materialized
    version. Reads from the same universe cache that powers
    ``cell_ids_to_root_ids`` — positions ride along on every universe
    fetch, so this is a pure array lookup once the universe is warm.

    Live mode is not supported in v1 — returns an empty mapping. Live
    universes change with proofreading; per-cell position queries
    would be possible but would defeat the universe-cache pattern.
    """
    resolved = cfg.cell_id_lookup_resource()
    if resolved is None:
        raise ValueError(
            "This datastack has no cell_id forward lookup configured — set "
            "a `cell_id_lookup: {kind, name}` block in the datastack YAML."
        )
    view, lookup_kind, cell_id_column = resolved
    cell_ids = [int(x) for x in cell_ids]
    if not cell_ids:
        return {}
    if is_live(mat_version):
        return {cid: None for cid in cell_ids}
    universe = _get_universe(
        client=client,
        view=view,
        kind=lookup_kind,
        datastack=datastack,
        mat_version=int(mat_version),
        cell_id_column=cell_id_column,
    )
    return dict(zip(cell_ids, universe.cell_to_pos.get_many(cell_ids)))


def root_ids_to_cell_ids(
    *,
    client,
    cfg,
    mat_version: int | str | None,
    datastack: str,
    root_ids: Iterable[int],
) -> dict[int, int | None]:
    """Resolve current root ids → cell ids. Unmapped or ambiguous → None.

    Fast paths, none of which call CAVE: the per-root cache; then, if
    the materialized universe for ``(datastack, mat_version)`` is
    already loaded, its inverse map; then any materialized soma table
    the decoration service holds in L1 for this datastack (single-soma
    root → its cell id, multi-soma → ``None``).

    Slow path: query ``root_id_lookup_main_table`` filtered by the
    misses, fall through to ``root_id_lookup_alt_tables`` for anything
    still unmapped (split/merge edge cases the lookup view doesn't
    cover). Per-root results land on ``_root_to_cell`` so subsequent
    calls hit warm.

    ``root → cell`` is invariant once known, regardless of mat_version
    (a root id is a frozen identifier). The per-root cache TTL is long
    because of this; even unmapped (None) results are cached to skip
    re-querying for orphan root ids.
    """
    root_ids = [int(x) for x in root_ids if int(x) != 0]
    if not root_ids:
        return {}

    out: dict[int, int | None] = {}
    misses: list[int] = []

    # Pass 1: per-root cache (forever-stable values).
    with _lock:
        for rid in root_ids:
            hit = _root_to_cell.get((datastack, rid), _SENTINEL)
            if hit is _SENTINEL:
                misses.append(rid)
            else:
                out[rid] = hit

    # Pass 2: universe inverse (only when a materialized mv is in play
    # and its universe is already loaded — we never trigger a cold
    # universe fetch from the reverse path because the main+alt-table
    # query is usually narrower and faster for a small set of root_ids).
    # Ahead of the soma table: the universe is the datastack's configured
    # lookup resource, and it is what the per-root cache was pre-warmed
    # from when the universe used to be bulk-copied into it.
    live = is_live(mat_version)
    if misses and not live and mat_version is not None:
        universe = _cached_universe_for_reverse_lookup(
            cfg=cfg,
            datastack=datastack,
            mat_version=int(mat_version),
        )
        if universe is not None:
            found = universe.root_to_cell.get_many(misses, default=_SENTINEL)
            hits = {r: c for r, c in zip(misses, found) if c is not _SENTINEL}
            if hits:
                out.update(hits)
                # Promote the roots asked about (not the table) so later
                # calls hit even after the universe entry is evicted.
                with _lock:
                    for rid, cid in hits.items():
                        _root_to_cell[(datastack, rid)] = cid
                misses = [rid for rid in misses if rid not in hits]

    # Pass 2b: a soma table the decoration cache already holds. Read-only
    # and L1-only; hits are promoted like universe hits above.
    if misses:
        soma_hits = _soma_root_to_cell(datastack, misses)
        if soma_hits:
            with _lock:
                for rid, cid in soma_hits.items():
                    out[rid] = cid
                    _root_to_cell[(datastack, rid)] = cid
            misses = [rid for rid in misses if rid not in soma_hits]

    if not misses:
        return out

    main = cfg.root_id_lookup_main_table  # RootIdLookupTable | None
    if main is None:
        raise ValueError("This datastack has no root_id_lookup_main_table configured.")

    # Pass 3: main_table + alt_tables (CAVE call).
    fresh: dict[int, int | None] = {rid: None for rid in misses}
    pinned_ts = current_timestamp()

    # Main table: pt_root_column → cell_id_column (both configurable;
    # default to pt_root_id → id, matching the long-standing CAVE
    # annotation convention). Drop rows where the same root appears
    # multiple times — that's an ambiguous mapping; leave None.
    qf = client.materialize.tables[main.name](**{main.pt_root_column: misses})
    df = run_query(qf, live=live, timestamp=pinned_ts, split_positions=False)
    if not df.empty:
        df = df.drop_duplicates(subset=main.pt_root_column, keep=False)
        # Column-wise zip, not `iterrows`: the latter materializes a
        # Series per row (object-dtype boxing of every column) for a
        # two-column read.
        for rid, cid in zip(
            df[main.pt_root_column].astype("int64").tolist(),
            df[main.cell_id_column].astype("int64").tolist(),
        ):
            if rid in fresh:
                fresh[rid] = cid

    # Alt tables for any root ids still unmapped. Each alt names its
    # own filter column (default `pt_ref_root_id`) and payload column
    # (default `target_id`); we rename both to the internal
    # `pt_root_id` / `id` convention so the downstream dedupe + read
    # works uniformly across heterogeneous alt-table schemas.
    for alt in cfg.root_id_lookup_alt_tables:
        unmapped = [rid for rid, cid in fresh.items() if cid is None]
        if not unmapped:
            break
        try:
            qf = client.materialize.tables[alt.name](**{alt.pt_root_column: unmapped})
            df = run_query(qf, live=live, timestamp=pinned_ts, split_positions=False)
        except Exception:
            continue
        if df.empty:
            continue
        df = df.rename(
            columns={
                alt.pt_root_column: "pt_root_id",
                alt.cell_id_column: "id",
            }
        )
        if "pt_root_id" not in df.columns or "id" not in df.columns:
            continue
        df = df.drop_duplicates(subset="pt_root_id", keep=False)
        for rid, cid in zip(
            df["pt_root_id"].astype("int64").tolist(),
            df["id"].astype("int64").tolist(),
        ):
            if rid in fresh and fresh[rid] is None:
                fresh[rid] = cid

    # Cache successes AND known-unmapped (None) — saves repeated misses
    # for orphan root ids.
    with _lock:
        for rid, cid in fresh.items():
            _root_to_cell[(datastack, rid)] = cid

    out.update(fresh)
    return out
