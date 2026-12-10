"""Merge decoration-table snapshots onto a base table's row frame.

The table browser's counterpart to what `services/neuron.py` does for
partner rows and `services/embeddings/query.py` does for the explorer's
cell frame: take a frame that has a root_id column, and widen it with
`<table>.<column>` columns pulled from cached whole-table snapshots.

Kept separate from the endpoint so the merge — the part with the
interesting failure modes (dtype coercion, many-rows-per-root, null keys)
— is unit-testable without Flask or a CAVE client.
"""

import logging
from collections.abc import Sequence
from typing import Any

import pandas as pd

from .columnar_lookup import lookup_records
from .decoration import TableSnapshot

logger = logging.getLogger(__name__)


def extract_join_ids(df: pd.DataFrame, join_column: str) -> list[int | None]:
    """Positional root_ids for each row, `None` where unusable.

    `None` covers null/NA and the sentinel `0` that CAVE uses for "no root"
    — joining on either would be a false match against a decoration table.

    Returns a plain list rather than a Series so the merge below can index
    it positionally without carrying the frame's index around.
    """
    if join_column not in df.columns:
        raise KeyError(join_column)
    out: list[int | None] = []
    for value in df[join_column].tolist():
        if value is None or value is pd.NA:
            out.append(None)
            continue
        try:
            if pd.isna(value):
                out.append(None)
                continue
        except (TypeError, ValueError):
            pass
        try:
            as_int = int(value)
        except (TypeError, ValueError):
            out.append(None)
            continue
        out.append(None if as_int == 0 else as_int)
    return out


def join_column_dtype_warning(df: pd.DataFrame, join_column: str) -> str | None:
    """Report a float-typed join column, which silently corrupts big ids.

    A root_id past 2**53 cannot round-trip through float64. CAVE returns
    the column as float when the underlying join had missing values, and by
    the time it reaches us the low bits are already gone — so this cannot
    be *fixed* here, only surfaced. Without it, the symptom is a
    mysteriously low match rate with no explanation.
    """
    if join_column not in df.columns:
        return None
    if pd.api.types.is_float_dtype(df[join_column]):
        return str(df[join_column].dtype)
    return None


def merge_decoration_columns(
    df: pd.DataFrame,
    snapshots: dict[str, TableSnapshot],
    join_ids: Sequence[int | None],
    *,
    order: Sequence[str] | None = None,
) -> tuple[pd.DataFrame, dict[str, dict[str, int]]]:
    """Widen `df` with `<table>.<column>` columns from `snapshots`.

    Returns `(frame, stats)` where `stats[table]` carries
    `rows_matched` / `rows_unmatched`. Those two are the join-coverage
    disclosure: without them a blank cell is ambiguous between "this root
    has no record in that table" and "this root isn't in this
    materialization at all".

    Tables whose status is `unavailable` contribute **no columns at all**,
    rather than a column of nulls. A null column would be indistinguishable
    from real absent data; omitting it lets the caller say "this table
    failed to load" instead of implying every row lacks a value.

    Column values are assigned as plain Python lists so pandas keeps its own
    dtype inference (int64 when dense, float64/NaN when sparse, object for
    strings). Building a frame via `from_dict(orient="index").reindex()`
    looks more vectorized but coerces dense integer columns to float on any
    gap, and materializes the entire snapshot.
    """
    if len(join_ids) != len(df):
        raise ValueError(
            f"join_ids length {len(join_ids)} does not match frame length {len(df)}"
        )
    stats: dict[str, dict[str, int]] = {}
    names = list(order) if order is not None else list(snapshots)
    for name in names:
        snap = snapshots.get(name)
        if snap is None:
            continue
        if snap.status == "unavailable":
            stats[name] = {"rows_matched": 0, "rows_unmatched": len(join_ids)}
            continue
        # One vectorized read for the distinct roots on screen, then one
        # list per column — not `tables x columns x rows` lookups, and
        # never a walk of the cached whole-table snapshot.
        found = lookup_records(snap.rows, {rid for rid in join_ids if rid is not None})
        records = [None if rid is None else found.get(rid) for rid in join_ids]
        matched = sum(1 for r in records if r is not None)
        # Of the rows that did NOT match, how many failed because this table
        # is not m:1 over their root — i.e. it has several conflicting rows
        # for that cell and none can be shown. Scoped to the rows actually
        # on screen: the table-wide count is a property of the table, not of
        # what the user is looking at, and quoting it here would alarm out of
        # proportion (one cell-type table has ~1100 table-wide, while a given
        # view may contain none of them).
        ambiguous_rows = (
            sum(1 for rid in join_ids if rid is not None and rid in snap.ambiguous)
            if snap.ambiguous
            else 0
        )
        stats[name] = {
            "rows_matched": matched,
            "rows_unmatched": len(records) - matched,
            "rows_ambiguous": ambiguous_rows,
            "ambiguous_sample": [
                str(rid)
                for rid in sorted(
                    {rid for rid in join_ids if rid is not None and rid in snap.ambiguous}
                )[:3]
            ],
        }
        for column in snap.columns:
            values: list[Any] = [
                None if record is None else record.get(column) for record in records
            ]
            df[f"{name}.{column}"] = values
    return df, stats


def decoration_column_groups(
    snapshots: dict[str, TableSnapshot],
    *,
    order: Sequence[str],
) -> list[dict[str, Any]]:
    """`{name, kind, columns}` groups for the attached tables.

    Matches the `ColumnGroup` contract the connectivity bundle and the
    explorer's cell list already emit, so the SPA renders one grouped
    header for both surfaces. Order follows the caller's requested `?dec=`
    order rather than dict order, so the header is stable and predictable.

    An `unavailable` table still gets a group (with no columns) so the SPA
    can render its chip in a degraded state rather than having it silently
    vanish from the header.
    """
    groups: list[dict[str, Any]] = []
    for name in order:
        snap = snapshots.get(name)
        if snap is None:
            continue
        groups.append({
            "name": name,
            "kind": "table",
            "columns": [f"{name}.{c}" for c in snap.columns],
        })
    return groups
