"""Predicate filtering over merged `<table>.<column>` frames.

The `<table>.<col>:<op>:<val>[,...]` clause grammar behind the SPA's
`?cells=` (Feature Explorer scope, `/neuron` plot scope) and `?dec_filter=`
(table browser merged-column filter). Two halves:

- :func:`parse_cell_filters` turns the URL string into `CellFilter` records,
  raising `ValueError` on a malformed clause so the endpoint can return a
  422 the user can fix from the URL.
- :func:`apply_cell_filters` applies them as vectorized row masks against a
  *materialized* dataframe whose decoration columns are already merged on
  as `<table>.<column>` keys.

Deliberately dependency-light: pandas + pydantic, and **no imports from
this package**. Its original home, `services/plots.py`, imports `plotly`
and `services/neuron` at module top; the table-rows path needs the filter
grammar and neither of those. (Importing anything under
`cave_data_viewer.api` still executes `api/__init__.py`, which wires the
whole app — so the win here is the decoupled import edge, not a faster
cold start. `tests/test_cell_filters_standalone.py` pins the edge.)

Note on `nonnull` / `null`: these are the ops that make "rows with any
record in this table" expressible, which the SQL-side `parse_filters`
grammar in `services/tables.py` cannot say. That asymmetry is why merged
filters use this grammar rather than the `?col=val` one.
"""

from typing import Literal

import pandas as pd
from pydantic import BaseModel

# Operators applied row-wise against a decoration column. Strings vs numerics
# are kept loose: comparisons coerce to float when both sides parse, otherwise
# string-compare. `in` / `notin` use `|`-separated values inside the URL.
CellFilterOp = Literal[
    "eq", "ne", "gt", "gte", "lt", "lte", "in", "notin", "nonnull", "null",
]


class CellFilter(BaseModel):
    """One predicate against a decoration column. Predicates AND together."""
    table: str          # decoration table name (or cell-type table)
    column: str         # bare column name on that table
    op: CellFilterOp
    value: str | None = None   # null for nonnull/null ops; pipe-split for in/notin


def parse_cell_filters(raw: str | None) -> list[CellFilter]:
    """Parse the `<table>.<col>:<op>:<val>[,...]` clause string into filters.

    Tolerates leading/trailing whitespace and empty entries. Bad clauses raise
    ValueError so the endpoint returns a 422 the user can fix from the URL.

    Clauses prefixed with `~` are disabled (the SPA's "off" toggle). They're
    skipped silently — the backend only sees the active filter set, so it
    doesn't have to track enable/disable state. Disabled clauses still need
    to parse cleanly so a typo'd disabled predicate is caught the moment the
    user toggles it back on.

    The `seed` pseudo-table is accepted here and resolved (or skipped) by
    :func:`apply_cell_filters`; callers with no seed column space of their
    own — the table-rows path — reject `table == "seed"` themselves rather
    than letting a clause silently go inert.
    """
    if not raw:
        return []
    out: list[CellFilter] = []
    for clause in raw.split(","):
        clause = clause.strip()
        if not clause:
            continue
        disabled = clause.startswith("~")
        if disabled:
            clause = clause[1:].strip()
            if not clause:
                continue
        # Split on the first two colons only — values may legitimately contain
        # colons (e.g. ISO timestamps in the future).
        head, _, rest = clause.partition(":")
        op_str, _, value = rest.partition(":")
        if not head or not op_str:
            raise ValueError(f"cells clause {clause!r} must be 'table.col:op:val'")
        if "." not in head:
            raise ValueError(f"cells clause {clause!r} must qualify column as table.col")
        table, _, column = head.partition(".")
        if not table or not column:
            raise ValueError(f"cells clause {clause!r} has empty table or column")
        if op_str not in ("eq", "ne", "gt", "gte", "lt", "lte", "in", "notin", "nonnull", "null"):
            raise ValueError(f"cells clause {clause!r} has unknown op {op_str!r}")
        if disabled:
            continue  # parsed for validation, then dropped
        out.append(CellFilter(
            table=table.strip(),
            column=column.strip(),
            op=op_str,  # type: ignore[arg-type]
            value=value if value != "" else None,
        ))
    return out


# Truthy-ish strings that map to True for boolean-coerced comparisons. The
# proofreading_status_and_strategy.status_axon column lands on the SPA as
# Python booleans, but in the URL the user types "t" or "true". The
# vectorized comparator below uses these to coerce the rhs to a real bool
# when the lhs column is boolean-typed.
_BOOL_TRUE = {"true", "t", "1", "yes", "y"}
_BOOL_FALSE = {"false", "f", "0", "no", "n"}

# Pandas vector method names for each ordered/equality op. The values are
# the dataframe-element op names (`series.eq`, `series.gt`, ...) used by
# `_comparison_mask`. Centralised so any future op additions touch one
# place — and so the dispatch dict acts as the canonical op enumeration
# matching `CellFilterOp`.
_VEC_OP: dict[str, str] = {
    "eq": "eq", "ne": "ne",
    "gt": "gt", "gte": "ge",
    "lt": "lt", "lte": "le",
}


def _is_boolish_series(series: pd.Series) -> bool:
    """True when the column is bool-shaped enough to deserve bool-coercion
    of the rhs. Covers `bool` / nullable `boolean` dtypes directly, plus
    object-dtype columns whose first non-null value is a Python bool —
    decoration tables (e.g. `proofreading_status_and_strategy.status_axon`)
    arrive as `object` since the underlying CAVE return preserves None,
    so a strict `is_bool_dtype` check would miss them.
    """
    if pd.api.types.is_bool_dtype(series):
        return True
    if series.dtype == object:
        sample = series.dropna()
        if len(sample) > 0:
            return isinstance(sample.iloc[0], bool)
    return False


def _comparison_mask(series: pd.Series, op: str, rhs: str) -> pd.Series:
    """Vectorized eq/ne/gt/gte/lt/lte mask for a single decoration column.

    Coercion rules mirror the legacy per-row `_coerce_pair` logic:
      - Bool-shaped column (incl. object-with-bools) → coerce rhs against
        `_BOOL_TRUE` / `_BOOL_FALSE`.
      - Numeric-coercible rhs and at least one numeric value in series →
        cast both sides to float, comparison via pandas vector ops.
      - Otherwise → string compare via `astype(str)`.

    NaN / NA values fail every comparison (including `ne`, matching the
    legacy `if a is None: return False` branch). Implemented with
    `.fillna(False)` on the result mask.
    """
    method = _VEC_OP[op]
    # NA short-circuit: legacy `_cmp` returned False whenever the value
    # normalized to None, including for `ne`. Pandas vector comparisons
    # don't preserve that semantics — `pd.NA != x` evaluates to True for
    # numeric NaN and `None != True` is True at the Python level. We AND
    # every result with `notna()` to enforce "NA fails every op".
    not_na = series.notna()

    # Boolean column path. The rhs comes in as a URL string; coerce it to
    # a real bool when it's a known truthy/falsy token, else short-circuit
    # to an empty mask (the legacy impl would TypeError on bool vs str
    # and the per-row catch returned False).
    if _is_boolish_series(series):
        rl = rhs.strip().lower()
        if rl in _BOOL_TRUE:
            rhs_v: object = True
        elif rl in _BOOL_FALSE:
            rhs_v = False
        else:
            return pd.Series(False, index=series.index)
        cmp = getattr(series, method)(rhs_v).fillna(False).astype(bool)
        return cmp & not_na

    # Numeric path. Try to parse rhs as a float; if that succeeds and the
    # column has at least one numeric value, do the whole comparison in
    # the numeric domain. Non-numeric cells become NaN; we mask them out
    # via `coerced.notna()` (a column with mixed numerics + strings has
    # the strings excluded — they wouldn't have compared meaningfully
    # anyway). At least one numeric value is required to avoid silently
    # coercing an all-string column to NaN and producing an empty mask
    # when the user clearly meant a string compare.
    try:
        rhs_f = float(rhs)
    except (TypeError, ValueError):
        rhs_f = None
    if rhs_f is not None:
        coerced = pd.to_numeric(series, errors="coerce")
        if coerced.notna().any():
            cmp = getattr(coerced, method)(rhs_f).fillna(False).astype(bool)
            return cmp & coerced.notna()

    # String fallback. NaN cells become "nan" via astype(str), but we still
    # mask them out so a user filter `ne:"foo"` doesn't accidentally match
    # NA rows (NaN's stringified form != "foo" → True without the mask).
    cmp = getattr(series.astype(str), method)(rhs).astype(bool)
    return cmp & not_na


def apply_cell_filters(df: pd.DataFrame, filters: list[CellFilter]) -> pd.DataFrame:
    """Apply each predicate as a row mask. Missing columns raise ValueError so
    the user gets a clear 422 instead of an empty plot.

    Operates on the *materialized* dataframe — by the time we get here the
    decoration columns have been merged on as `<table>.<column>` keys.

    Vectorized — every op resolves to a pandas vector op (`series.eq`,
    `series.gt`, etc.) so a 10K-row partner frame filters in microseconds
    rather than the millisecond range the per-row `series.map(_cmp)` cost.
    """
    if not filters:
        return df
    if df.empty:
        return df
    for f in filters:
        # The `seed` pseudo-table is the connectivity-seed column space.
        # Its frame columns are bare-underscore (`seed_is_partner`), not
        # dotted, so a `seed.is_partner` predicate maps to `seed_is_partner`.
        col = f"seed_{f.column}" if f.table == "seed" else f"{f.table}.{f.column}"
        if col not in df.columns:
            if f.table == "seed":
                # A `seed.*` predicate with no active connectivity seed
                # (or one referencing a seed column that no longer
                # exists) is inert — the seed projection simply isn't on
                # the frame. Skip it rather than failing the whole
                # request; the SPA also strips stale seed clauses from
                # ?cells= so the displayed filter stays coherent.
                continue
            raise ValueError(
                f"cells filter references column {col!r} which is not loaded — "
                f"add the table to decoration_tables, or remove the predicate."
            )
        series = df[col]
        if f.op == "nonnull":
            mask = series.notna()
        elif f.op == "null":
            mask = series.isna()
        elif f.op in ("in", "notin"):
            # `|`-separated value list. Stringify both sides for comparison
            # so the numeric cell `5` matches the URL token `"5"`. NaN
            # cells become "nan" — won't match any user-typed token, which
            # matches the legacy impl's effective behavior.
            wanted = [v.strip() for v in (f.value or "").split("|") if v.strip()]
            mask = series.astype(str).isin(wanted)
            if f.op == "notin":
                mask = ~mask
        else:
            if f.value is None:
                raise ValueError(f"cells op {f.op!r} requires a value")
            mask = _comparison_mask(series, f.op, f.value)
        df = df[mask]
    # Return a copy, not a view onto the caller's frame: callers attach
    # further columns to the filtered result (spatial features on the plot
    # path), which on a slice trips pandas' chained-assignment warning and
    # is not guaranteed to write through.
    return df.copy()
