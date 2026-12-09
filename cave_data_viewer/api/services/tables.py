import re
from collections.abc import Sequence
from typing import Any

import pandas as pd

from ..errors import ApiError
from .keys import is_live
from .query_runner import run_query


def is_view_name(client, name: str) -> bool:
    """Return True if `name` is a CAVE view (vs a table) for this client.

    Probes ``get_tables()`` first, then ``get_views()``. Both are cached
    in `table_meta_cache` upstream, so this is essentially free after the
    first call per request. Defaults to False (table) when both probes
    fail — the caller's downstream query will surface a clearer error
    than this helper could.

    The same logic lives inline on `TableQuery._detect_is_view` for the
    table-rows endpoint; this module-level export lets the decoration
    fetchers in `services/decoration.py` dispatch to the right manager
    (``client.materialize.views`` vs ``.tables``) without duplicating the
    probe.
    """
    try:
        if name in client.materialize.get_tables():
            return False
    except Exception:
        pass
    try:
        if name in client.materialize.get_views():
            return True
    except Exception:
        pass
    return False


# Query params the endpoint consumes itself. Never forwarded to CAVE as a
# column filter.
#
# `dec` / `dec_join_column` / `dec_filter` drive decoration merging. Adding
# them here means a table with a real column of one of those names becomes
# unfilterable on that column — the `dec_` prefix keeps the collision
# surface narrow, and no CAVE schema in practice uses these names.
# `tests/test_table_filters.py` pins that they never reach CAVE.
_RESERVED_PARAMS = {"offset", "limit", "mat_version", "is_view",
                    "select_columns", "split_positions",
                    "dec", "dec_join_column", "dec_filter"}

# Django-style suffixes for range / inequality filters. Map URL suffix → CAVE
# auto-detect operator key. CAVE's `client.materialize.tables[name](**kwargs)`
# accepts a per-column dict shaped `{">": 5, "<=": 10, ...}` and dispatches
# to filter_greater_dict / filter_less_equal_dict / etc. internally; we just
# have to coerce the URL into that dict shape.
_RANGE_SUFFIXES: dict[str, str] = {
    "__gt": ">",
    "__gte": ">=",
    "__lt": "<",
    "__lte": "<=",
}

# A filter key becomes a column name on the attrs-generated filter class
# `client.materialize.tables[name](**kwargs)` builds, so it has to look
# like a Python identifier. 64 chars is well past any real CAVE column
# name and keeps a pathological query string out of the error text.
_FILTER_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

# Static baseline of names that must never be forwarded as a filter.
#
# Two families:
#
# 1. `caveclient` query kwargs — the parameters of
#    `MaterializationClient.query_table` / `.live_live_query`, which are
#    what `TableQuery.rows` eventually spreads into `qf.query()` /
#    `qf.live_query()`. A URL param sharing one of these names lands as a
#    duplicate keyword or silently overrides a value this service is
#    responsible for (pagination, resolution, the live timestamp).
# 2. The attrs meta-fields `make_class_vals` puts on the filter class
#    (`_base_table`, `_reference_table`); they are `init=False`, so
#    passing them is an immediate `TypeError`.
#
# The set is unioned with the *installed* caveclient's real signatures at
# import (see `_cave_query_kwargs`) so a caveclient that grows a new
# parameter is covered without a code change here; the baseline is what
# survives if that introspection ever fails.
_CAVE_QUERY_KWARG_BASELINE = frozenset(
    {
        "table",
        "timestamp",
        "joins",
        "suffixes",
        "filter_in_dict",
        "filter_out_dict",
        "filter_equal_dict",
        "filter_greater_dict",
        "filter_less_dict",
        "filter_greater_equal_dict",
        "filter_less_equal_dict",
        "filter_spatial_dict",
        "filter_regex_dict",
        "select_columns",
        "offset",
        "limit",
        "datastack_name",
        "return_df",
        "split_positions",
        "materialization_version",
        "metadata",
        "merge_reference",
        "desired_resolution",
        "get_counts",
        "random_sample",
        "log_warning",
        "allow_missing_lookups",
        "allow_invalid_root_ids",
        "_base_table",
        "_reference_table",
    }
)


def _cave_query_kwargs() -> frozenset[str]:
    """Baseline ∪ the installed caveclient's actual query signatures.

    Introspection is best-effort: `caveclient` moves ahead of the pinned
    version (see CLAUDE.md), so reading the real signatures keeps the
    guard current, while the union with the baseline means an import or
    signature change can only ever *widen* the reserved set, never open a
    hole in it.
    """
    names = set(_CAVE_QUERY_KWARG_BASELINE)
    try:
        import inspect

        from caveclient.materializationengine import MaterializationClient

        for method_name in ("query_table", "live_live_query", "query_view"):
            method = getattr(MaterializationClient, method_name, None)
            if method is None:
                continue
            for param in inspect.signature(method).parameters.values():
                if param.name != "self":
                    names.add(param.name)
    except Exception:  # pragma: no cover - defensive, see docstring
        pass
    return frozenset(names)


_RESERVED_FILTER_KEYS = _cave_query_kwargs()


def _validate_filter_key(key: str, raw_param: str) -> None:
    """Reject a filter key that can't be a CAVE column name.

    Without this, `parse_filters` forwarded *every* non-reserved query
    param straight into `client.materialize.tables[name](**filters)`. A
    param that happened to share a caveclient keyword (`?limit=`-style
    collisions, `?desired_resolution=`, `?timestamp=`) surfaced as a
    `TypeError` deep in caveclient and was relayed to the caller as a
    502 `cave_upstream` — "CAVE is broken" for what is a request bug.
    """
    if not _FILTER_KEY_PATTERN.match(key):
        raise ApiError(
            422,
            "invalid_filter",
            f"filter name {raw_param!r} is not a valid column name",
            hint="Column names must match [A-Za-z_][A-Za-z0-9_]* and be at "
            "most 64 characters.",
        )
    if key in _RESERVED_FILTER_KEYS:
        raise ApiError(
            422,
            "invalid_filter",
            f"filter name {key!r} is reserved by the query layer and cannot "
            "be used as a column filter",
            hint=f"Reserved names: {', '.join(sorted(_RESERVED_FILTER_KEYS))}",
        )


def parse_filters(query_args: dict[str, str]) -> dict[str, Any]:
    """Build a CAVE filter kwargs dict from URL query params.

    Three URL shapes:
      `?col=val`                 → equality                  `{col: val}`
      `?col=a,b,c`               → IN                        `{col: [a, b, c]}`
      `?col__gt=5&col__lte=10`   → range                     `{col: {">": 5, "<=": 10}}`

    Equality and range-on-the-same-column compose: `?col=5&col__gt=5` would
    set both an equality and a `>` op (CAVE auto-detect rejects ambiguous
    combinations, so this is a user error rather than something we mediate).

    Reserved params (`offset`, `limit`, `mat_version`, `is_view`,
    `select_columns`, `split_positions`) are passed through unchanged to
    the request handler — they're for the endpoint, not for CAVE.

    Every remaining key is checked by :func:`_validate_filter_key` before
    it becomes a CAVE kwarg; anything that isn't shaped like a column
    name, or that collides with a caveclient query parameter, raises
    ``ApiError(422, "invalid_filter")`` here rather than a 502 from the
    depths of caveclient.
    """
    filters: dict[str, Any] = {}
    range_buckets: dict[str, dict[str, Any]] = {}
    for key, raw in query_args.items():
        if key in _RESERVED_PARAMS:
            continue
        # Range suffix? Strip and accumulate into a per-column op-dict.
        suffix_match = next(
            ((sfx, op) for sfx, op in _RANGE_SUFFIXES.items() if key.endswith(sfx)),
            None,
        )
        if suffix_match is not None:
            sfx, op = suffix_match
            col = key[: -len(sfx)]
            if not col:
                continue
            # Validate the *stripped* column name: `?limit__gt=5` is the
            # same collision as `?limit=5`, one suffix removed.
            _validate_filter_key(col, key)
            range_buckets.setdefault(col, {})[op] = _coerce(raw)
            continue
        _validate_filter_key(key, key)
        # Plain equality / IN.
        if "," in raw:
            filters[key] = [_coerce(part) for part in raw.split(",") if part.strip()]
        else:
            filters[key] = _coerce(raw)

    # Merge range buckets into the result. If the user *also* sent an equality
    # filter for the same column we'd be conflating two semantics — favor the
    # range dict since the explicit suffix is the more deliberate signal.
    for col, op_dict in range_buckets.items():
        filters[col] = op_dict
    return filters


def _coerce(value: str):
    value = value.strip()
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return value


class TableQuery:
    def __init__(
        self,
        client,
        name: str,
        *,
        filters: dict[str, Any] | None = None,
        is_view: bool | None = None,
        mat_version: int | str | None = None,
    ):
        self.client = client
        self.name = name
        self.filters = filters or {}
        self.is_view = is_view if is_view is not None else self._detect_is_view()
        self._mgr = client.materialize.views if self.is_view else client.materialize.tables
        self.mat_version = mat_version
        if self.is_view and is_live(mat_version):
            raise ValueError(
                "Views are only available in materialized mode; "
                "pass an explicit mat_version to query a view."
            )

    def _detect_is_view(self) -> bool:
        return is_view_name(self.client, self.name)

    def rows(
        self,
        *,
        offset: int = 0,
        limit: int = 500,
        split_positions: bool = True,
        select_columns: list[str] | None = None,
        desired_resolution: list[float] | None = None,
    ) -> pd.DataFrame:
        """Pull rows from the table or view.

        `desired_resolution` is forwarded to the CAVE materialization query so
        position columns come back rescaled to that voxel resolution. Pass the
        datastack's viewer_resolution (typically `[4, 4, 40]` for minnie) to
        get position values in the same units a stock Neuroglancer link uses —
        the SPA can paste them straight into a viewer state without any
        nm-conversion at our layer. Default `None` keeps the table's native
        resolution.
        """
        qf = self._mgr[self.name](**self.filters)
        kwargs: dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "split_positions": split_positions,
        }
        if select_columns:
            kwargs["select_columns"] = select_columns
        if desired_resolution is not None:
            kwargs["desired_resolution"] = desired_resolution
        # Views always use .query(); tables dispatch on live mode.
        live = (not self.is_view) and is_live(self.mat_version)
        # Pinned consistency timestamp from the request (live mode only).
        # Outside a request context `current_timestamp` returns None and
        # `run_query` falls back to `now()`.
        from .request_state import current_timestamp
        return run_query(qf, live=live, timestamp=current_timestamp(), **kwargs)


# A decoration join key has to be a root_id column: decoration snapshots are
# keyed by root_id (see `_decoration_df_to_lookup`). Deliberately narrow —
# joining on an arbitrary column would silently produce an all-null merge.
_JOIN_COLUMN_PATTERN = re.compile(r"^(?:root_id|[A-Za-z_][A-Za-z0-9_]{0,55}_root_id)$")

# Preferred join column when a table has several. `pt_root_id` is the CAVE
# convention for "the root this annotation is attached to."
_PREFERRED_JOIN_COLUMN = "pt_root_id"


class AmbiguousJoinColumn(ValueError):
    """Several root_id columns and no explicit choice.

    Carries `candidates` so the endpoint can put them in the 422 body —
    a synapse table has both `pre_pt_root_id` and `post_pt_root_id`, and
    picking one silently would mislabel every merged value.
    """

    def __init__(self, candidates: list[str]):
        self.candidates = candidates
        super().__init__(
            "several root_id columns to join on: "
            f"{', '.join(candidates)} — pass dec_join_column to choose"
        )


class NoJoinColumn(ValueError):
    """No root_id column, so decorations cannot be joined at all."""


def validate_join_column_name(raw: str) -> str:
    """Shape-check an explicit `dec_join_column`.

    Runs before any CAVEclient is built, matching `parse_filters`' "a
    malformed request is a 422 that costs zero upstream calls" convention.
    Presence in the frame can only be checked after the query (CAVE is the
    only source of a view's column list), so that check lives in
    :func:`resolve_join_column`.
    """
    name = raw.strip()
    if not _JOIN_COLUMN_PATTERN.match(name):
        raise ValueError(
            f"join column {raw!r} is not a root_id column; expected "
            "`root_id` or `<prefix>_root_id`"
        )
    return name


def find_root_id_columns(columns: Sequence[str]) -> list[str]:
    """Root-id-shaped columns in `columns`, in their original order."""
    return [c for c in columns if _JOIN_COLUMN_PATTERN.match(c)]


def resolve_join_column(
    columns: Sequence[str], explicit: str | None = None
) -> str:
    """Pick the root_id column to join decoration snapshots on.

    Order of preference:

    1. `explicit` (already shape-checked by
       :func:`validate_join_column_name`) — must be present in `columns`.
    2. `pt_root_id`, the CAVE convention.
    3. The single root-id column, when there is exactly one.

    Raises `KeyError` for an explicit name that isn't in the frame,
    :class:`NoJoinColumn` when there is no candidate, and
    :class:`AmbiguousJoinColumn` when there are several and the caller
    didn't choose.
    """
    candidates = find_root_id_columns(columns)
    if explicit is not None:
        if explicit not in columns:
            raise KeyError(explicit)
        return explicit
    if _PREFERRED_JOIN_COLUMN in candidates:
        return _PREFERRED_JOIN_COLUMN
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise NoJoinColumn(
            "this table has no root_id column, so decoration tables cannot "
            "be joined onto it"
        )
    raise AmbiguousJoinColumn(candidates)
