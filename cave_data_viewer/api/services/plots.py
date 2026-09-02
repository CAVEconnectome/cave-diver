"""Server-side plot rendering.

Plot recipes are declarative `PlotSpec` objects (loaded from YAML templates).
Server materializes the requested data slice from a `NeuronQuery`, applies any
optional decoration (cell_type / num_soma), passes through a `kind`-specific
builder that produces a Plotly figure, and returns its JSON to the client.

The PlotSpec abstraction is the seam where a future Bokeh / HoloViews backend
could plug in — the spec stays, the builders swap.
"""

import json
import logging
import re
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import yaml
from flask import current_app
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

from .categorical import (
    NULL_COLOR,
    NULL_LABEL,
    OTHER_COLOR,
    OTHER_LABEL,
    categorical_palette as _categorical_palette,
    get_unique_values,
    greyscale_ramp as _greyscale_ramp,
    rank_ordered_color_map,
    resolve_categorical_color_map,
)
from .neuron import NeuronQuery
from .timing import timer


# ----- schema -----------------------------------------------------------------

class DataQuery(BaseModel):
    """`source` selects the dataframe the plot draws from:
      - `partners_in`  — input partners only.
      - `partners_out` — output partners only.
      - `partners_both` — unified frame: one row per unique partner root_id,
        synapse counts and aggregations split into _in / _out columns
        (mirrors the SPA's "Both" tab; computed by `_build_unified_frame`).
      - `embedding_cells` — Feature Explorer source: one row per cell_id
        in a feature-table parquet, joined with any requested decoration
        columns through the resolver. Driven by a ``FeatureTableQuery``
        passed alongside (or in place of) the ``NeuronQuery``.
    """
    source: Literal["partners_in", "partners_out", "partners_both", "embedding_cells"]


# ----- cell filter ------------------------------------------------------------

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


def _parse_cells_param(raw: str | None) -> list[CellFilter]:
    """Parse the `cells=<table>.<col>:<op>:<val>[,...]` URL param into filters.

    Tolerates leading/trailing whitespace and empty entries. Bad clauses raise
    ValueError so the endpoint returns a 422 the user can fix from the URL.

    Clauses prefixed with `~` are disabled (the SPA's "off" toggle). They're
    skipped silently — the backend only sees the active filter set, so it
    doesn't have to track enable/disable state. Disabled clauses still need
    to parse cleanly so a typo'd disabled predicate is caught the moment the
    user toggles it back on.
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


def _apply_cell_filters(df: pd.DataFrame, filters: list[CellFilter]) -> pd.DataFrame:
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
    return df


class LayoutOverrides(BaseModel):
    title: str | None = None
    xaxis_title: str | None = None
    yaxis_title: str | None = None
    width: int | None = None
    height: int | None = None
    showlegend: bool | None = None


class PlotSpec(BaseModel):
    """A plot recipe.

    `kind` is the *primary* chart type. When `dynamic=True`, the resolver may
    override `kind` at request time based on which axes the caller binds:
    one axis → histogram (numeric x) or bar (non-numeric x / weight bound),
    two axes → scatter. Static specs (`dynamic=False`) keep `kind` exactly.

    `hue` and `size` are runtime channels for scatter / colored histogram.
    `color` is kept as a deprecated alias for `hue` so existing YAMLs that
    grouped bars by color continue to work; the resolver normalizes to `hue`.

    `weight` applies only on bar plots: when set, the implicit-count `groupby
    .size()` is replaced with `groupby[weight].sum()` so the bars show
    "synapses by cell type" rather than "partners per cell type".

    `color_map` is internal scratch space. The resolver fills it with a
    `{value: hex}` mapping for cell-type-table-backed hues so colors are
    deterministic and consistent across plots; builders apply it to
    `marker.color` directly. Excluded from JSON and not user-settable.
    """
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str = ""
    kind: Literal["bar", "histogram", "scatter", "stripplot", "heatmap"]
    data_query: DataQuery
    x: str | None = None       # column name on the source frame
    y: str | None = None       # column name; bar implies count if omitted
    hue: str | None = None     # column name for color/group split
    color: str | None = None   # deprecated alias for `hue` (back-compat)
    size: str | None = None    # numeric column → marker size for scatter
    weight: str | None = None  # numeric column to sum on bar; replaces row-count
    bins: int | None = None    # histogram only
    dynamic: bool = False      # accept runtime `bindings` overrides + auto-pick kind
    layout: LayoutOverrides = Field(default_factory=LayoutOverrides)
    color_map: dict | None = Field(default=None, exclude=True)
    # Full universe of distinct values for `x` when x is categorical and
    # provenance traces back to a cell-type / decoration table. Used by
    # `_build_bar` and `_build_stripplot` to render every category — even
    # ones with zero observations — as an explicit x-axis slot, so the
    # user can see true zeros (e.g. "this neuron has no PV partners")
    # rather than silently-missing buckets. None when x is intrinsic /
    # numeric / synthetic — fall back to observed-only ordering.
    x_universe: list | None = Field(default=None, exclude=True)
    # Same as `x_universe`, for the `y` axis. Only the heatmap (cat × cat) has
    # two categorical axes to complete; bar / stripplot leave this None.
    y_universe: list | None = Field(default=None, exclude=True)


# ----- loader -----------------------------------------------------------------

def load_plot_specs() -> dict[str, PlotSpec]:
    """Reload templates fresh on every call — they're tiny YAMLs."""
    out: dict[str, PlotSpec] = {}
    bundled_dir = Path(__file__).parent.parent / "templates" / "plots"
    _load_dir(bundled_dir, out)
    extra_dir = current_app.config.get("PLOT_TEMPLATE_DIR")
    if extra_dir:
        _load_dir(Path(extra_dir), out)
    return out


def _load_dir(path: Path, out: dict[str, PlotSpec]) -> None:
    if not path.is_dir():
        return
    for yaml_path in sorted(path.glob("*.yaml")):
        try:
            data = yaml.safe_load(yaml_path.read_text()) or {}
        except yaml.YAMLError as exc:
            logger.warning("skipping plot template %s: YAML parse error: %s", yaml_path, exc)
            continue
        if "name" not in data:
            data["name"] = yaml_path.stem
        try:
            spec = PlotSpec.model_validate(data)
        except ValidationError as exc:
            logger.warning("skipping plot template %s: validation error: %s", yaml_path, exc)
            continue
        out[spec.name] = spec


# ----- builders ---------------------------------------------------------------

def _format_label(col: str | None) -> str | None:
    """Render a bound-column reference for human-facing labels.

    Decoration-table columns ship as `<table>.<col>` (the dot is the
    internal join key — see `_provenance_for`). For axis titles and
    the colorbar header the dot is hard to read at small font sizes
    (`/` reads as a separator more clearly than `.`, which fights with
    the period as sentence punctuation). Bare-column references pass
    through unchanged. Weight-summed bars and synthetic columns
    (`direction`, `count`) have no dot to begin with.
    """
    if col is None:
        return None
    return col.replace(".", "/", 1) if "." in col else col


def _apply_auto_titles(fig: go.Figure, spec: PlotSpec) -> None:
    """Auto-fill axis titles from the bound columns when not already set.

    Plotly doesn't derive axis titles from explicitly-supplied trace data
    (only for `plotly.express` shorthand), so without this the SPA's
    collapsed picker chip would have to show every binding verbatim to
    convey what's plotted. With auto-titles, the chart self-documents:
    x-axis = `spec.x`, y-axis = `spec.y` / `spec.weight` / "count" depending
    on what the builder produced. Called *after* `_apply_layout` so any
    explicit override on the spec still wins.

    Decoration columns are rendered as `<table>/<col>` (slash form) rather
    than the internal `<table>.<col>` join key — see `_format_label`.
    """
    layout = fig.layout
    current_x = (
        layout.xaxis.title.text
        if layout.xaxis and layout.xaxis.title
        else None
    )
    current_y = (
        layout.yaxis.title.text
        if layout.yaxis and layout.yaxis.title
        else None
    )

    updates: dict = {}
    if not current_x and spec.x:
        updates["xaxis_title"] = _format_label(spec.x)
    if not current_y and spec.y:
        updates["yaxis_title"] = _format_label(spec.y)

    # Magnitude axis for single-axis bar / histogram. The bound axis carries
    # the variable; the *opposite* axis carries the count (or weight-sum).
    # x-only → magnitude on y (vertical bar / histogram); y-only → magnitude
    # on x (horizontal bar / y-axis histogram). Named after what's being
    # summed so the user reads "n_syn_in" or "count" directly off the chart.
    if spec.kind in ("bar", "histogram") and bool(spec.x) != bool(spec.y):
        magnitude = (_format_label(spec.weight) or "count") if spec.kind == "bar" else "count"
        if spec.x and not spec.y and not current_y:
            updates["yaxis_title"] = magnitude
        elif spec.y and not spec.x and not current_x:
            updates["xaxis_title"] = magnitude
    if updates:
        fig.update_layout(**updates)


def _apply_layout(fig: go.Figure, layout: LayoutOverrides) -> None:
    update: dict = {}
    if layout.title is not None:
        update["title"] = layout.title
    if layout.xaxis_title is not None:
        update["xaxis_title"] = layout.xaxis_title
    if layout.yaxis_title is not None:
        update["yaxis_title"] = layout.yaxis_title
    if layout.width is not None:
        update["width"] = layout.width
    if layout.height is not None:
        update["height"] = layout.height
    if layout.showlegend is not None:
        update["showlegend"] = layout.showlegend
    if update:
        fig.update_layout(**update)


def _resolve_hue(spec: PlotSpec) -> str | None:
    """`hue` wins over the deprecated `color` alias."""
    return spec.hue or spec.color


def _provenance_for(col: str) -> tuple[str | None, str]:
    """Return `(table, bare_column)` for a column reference.

    Decoration-table columns ship as `<table>.<col>` after `lookup_decorations`
    merges them in — this branch returns `(table, col)`. Bare names
    (synapse columns like `n_syn_in`/`num_syn`, synthetic columns like
    `direction`, soma columns like `num_soma`/`cell_id`) return
    `(None, col)`; the caller falls back to plotly's default colorway.
    """
    if "." in col:
        tbl, _, bare = col.partition(".")
        return tbl, bare
    return None, col


def _customdata(data: pd.DataFrame) -> list[str] | None:
    """Per-point root_id payload so the SPA can map plot-event picks back to
    table rows (drives the brushing feature). Always emitted when the column
    is present; consumers ignore it if they don't need it."""
    if "root_id" not in data.columns:
        return None
    return data["root_id"].astype(str).tolist()


# --- shared category-axis helpers (bar + stripplot) -----------------------
#
# Both builders put a categorical axis on x (vertical) or y (horizontal) and
# must agree on orientation, ordering, and *completeness* — otherwise a bar and
# a stripplot of the same cell-type column drift apart (different empty buckets,
# different orientation). Keeping these as one shared set is the contract.


def _orient_axes(cat_values, val_values, *, horizontal: bool) -> dict:
    """Map (category, value) onto plotly x/y for go.Bar / go.Box. Horizontal
    swaps the axes and flags `orientation='h'`, so the categorical axis lands on
    the same physical axis (y) in both the bar and the strip."""
    if horizontal:
        return {"x": val_values, "y": cat_values, "orientation": "h"}
    return {"x": cat_values, "y": val_values}


def _pin_category_axis(
    fig: go.Figure, categoryarray: list[str] | None, *, horizontal: bool
) -> None:
    """Pin the category axis to `categoryarray` so plotly honors our explicit
    order even when individual traces contribute only a subset of categories
    (the typical hue-split case)."""
    if not categoryarray:
        return
    if horizontal:
        fig.update_yaxes(categoryorder="array", categoryarray=categoryarray)
    else:
        fig.update_xaxes(categoryorder="array", categoryarray=categoryarray)


def _force_category_slots(
    fig: go.Figure, categoryarray: list[str] | None, *, horizontal: bool, fill: float
) -> None:
    """Render *every* category in `categoryarray`, including ones with no trace
    data. `categoryorder='array'` only orders categories that already appear in
    some trace — it won't conjure an empty universe category (a cell type this
    neuron has zero partners in). The bar surfaces those for free via its
    zero-fill reindex; a stripplot has no aggregation to reindex, so it
    registers the full set with an invisible one-point-per-category spacer
    sitting at an in-range `fill` value (so the axis range is untouched). This
    is what keeps the strip's empty buckets matching the bar's."""
    if not categoryarray:
        return
    fills = [fill] * len(categoryarray)
    coords = (
        {"x": fills, "y": list(categoryarray)}
        if horizontal
        else {"x": list(categoryarray), "y": fills}
    )
    fig.add_trace(go.Scatter(
        mode="markers",
        marker={"opacity": 0, "size": 0, "color": "rgba(0,0,0,0)"},
        showlegend=False,
        hoverinfo="skip",
        **coords,
    ))


def _build_bar(data: pd.DataFrame, spec: PlotSpec) -> go.Figure:
    if spec.x is None and spec.y is None:
        raise ValueError("bar plot requires `x` or `y`")

    # Explicit-both-axes path takes whatever the dataframe says; weight is a
    # no-op here because the user already chose what the bars should add up to.
    if spec.x is not None and spec.y is not None:
        fig = go.Figure([go.Bar(
            x=data[spec.x], y=data[spec.y],
            customdata=_customdata(data), showlegend=False,
        )])
        return fig

    # Single-axis implicit-aggregation path. The bound axis is the *category*
    # axis; the count / weight-sum lands on the opposite axis. x-only → the
    # classic vertical bar (categories along x); y-only → a horizontal bar
    # (categories along y, count along x), symmetric with the y-only
    # histogram so "bind to y" consistently means "variable on y, magnitude
    # on x" whether the variable is categorical or numeric.
    cat_axis = "x" if spec.x is not None else "y"
    cat_col = spec.x if cat_axis == "x" else spec.y
    horizontal = cat_axis == "y"
    hue = _resolve_hue(spec)

    # Weight column (when set) replaces the row-count: `groupby(...)[weight].sum()`
    # instead of `.size()`. Lets the user plot "synapses by cell type" by
    # binding `x=cell_type, weight=n_syn_in` rather than the default
    # "partners per cell type".
    use_weight = bool(spec.weight) and spec.weight in data.columns
    group_cols = [cat_col] + ([hue] if hue else [])
    if use_weight:
        # `dropna=False` on groupby so null category/hue still produces a bar;
        # the weight `.sum()` of an all-null bin is 0 (pandas skips NaN in sum).
        agg = (
            data.groupby(group_cols, dropna=False)[spec.weight]
                .sum()
                .reset_index(name=spec.weight)
        )
        val_col = spec.weight
    else:
        agg = data.groupby(group_cols, dropna=False).size().reset_index(name="count")
        val_col = "count"

    agg[cat_col] = agg[cat_col].fillna(NULL_LABEL).astype(str)

    # Category-axis ordering. A categorical axis goes case-folded alphabetical
    # with the null bucket pinned to the end — so "BC" sits in the same slot
    # whether the user is looking at neuron A or neuron B, which is the whole
    # point of having shareable per-neuron plots: visual comparison across
    # views relies on stable axis layout. A numeric category axis keeps the
    # legacy "tallest bars first" sort (useful for a top-N read on a
    # discrete-numeric axis like num_soma).
    cat_is_categorical = not pd.api.types.is_numeric_dtype(data[cat_col])
    categoryarray: list[str] | None = (
        _categorical_x_order(agg[cat_col], spec.x_universe) if cat_is_categorical else None
    )

    if hue:
        agg[hue] = agg[hue].fillna(NULL_LABEL).astype(str)
        fig = go.Figure()
        # When the resolver computed a universe-pinned color_map, apply it
        # per trace so bar colors line up with the same hue value's color
        # in any scatter plot on the rail. Without a color_map we fall back
        # to plotly's colorway, which the SPA's theme injects from `--cat-*`.
        for hue_value, sub in agg.groupby(hue, dropna=False):
            label = NULL_LABEL if pd.isna(hue_value) else str(hue_value)
            marker = None
            if spec.color_map is not None:
                marker = {"color": spec.color_map.get(label, NULL_COLOR)}
            fig.add_trace(go.Bar(
                name=label, marker=marker,
                **_orient_axes(sub[cat_col], sub[val_col], horizontal=horizontal),
            ))
        fig.update_layout(barmode="stack")
        _pin_category_axis(fig, categoryarray, horizontal=horizontal)
        return fig

    # No hue: one trace. Sort alphabetically for a categorical axis, otherwise
    # legacy value-descending. Per-bar colors still come from `color_map` when
    # the resolver populated one — keeps cell-type colors consistent even
    # without a hue binding.
    if categoryarray is not None:
        # `reindex` orders the bars to match `categoryarray`. When
        # `spec.x_universe` is set, the array also contains universe-only
        # values (cell types not present in this neuron's data). Filling
        # those missing rows with **explicit zeros** is the whole point of
        # the universe path — the user reads "this neuron has zero PV
        # partners" rather than "PV is missing from the chart". Hover shows
        # "0", which is the correct signal.
        agg = (
            agg.set_index(cat_col)
               .reindex(categoryarray)
               .reset_index()
        )
        agg[val_col] = agg[val_col].fillna(0)
    else:
        agg = agg.sort_values(val_col, ascending=False)
    # `showlegend=False` on the single-trace path so plotly doesn't render a
    # legend with an auto-named "trace 0" entry — there's no hue split to
    # disambiguate, the bar speaks for itself. Multi-trace branches above
    # keep the legend (each trace is a hue value).
    bar_kwargs: dict = {
        "showlegend": False,
        **_orient_axes(agg[cat_col], agg[val_col], horizontal=horizontal),
    }
    if spec.color_map is not None:
        bar_kwargs["marker"] = {
            "color": [spec.color_map.get(v, NULL_COLOR) for v in agg[cat_col]],
        }
    fig = go.Figure([go.Bar(**bar_kwargs)])
    _pin_category_axis(fig, categoryarray, horizontal=horizontal)
    return fig


# Past this integer span (max − min) we stop forcing per-integer bins and let
# plotly auto-bin. A num_soma (0–3) or small-count column reads best with one
# bin per integer; a synapse-count column (0–500) would otherwise explode into
# hundreds of one-wide bins, so it falls back to plotly's adaptive binning.
_INTEGER_BIN_MAX_SPAN = 50


def _integer_bins(series: pd.Series) -> dict | None:
    """Plotly `xbins`/`ybins` dict for unit-width, integer-centered bins —
    or None when integer binning doesn't apply.

    Returns a binning only when every non-null value is a whole number (true
    int dtype *or* floats like 2.0) and the span fits `_INTEGER_BIN_MAX_SPAN`.
    `start = lo − 0.5` centers each integer in its own bin so a bar sits
    *over* the value rather than straddling the gap between two integers (the
    misleading default for discrete-numeric columns like num_soma).
    """
    vals = pd.to_numeric(series, errors="coerce").dropna()
    if vals.empty or not bool((vals == vals.round()).all()):
        return None
    lo, hi = int(vals.min()), int(vals.max())
    if hi - lo > _INTEGER_BIN_MAX_SPAN:
        return None
    return {"start": lo - 0.5, "end": hi + 0.5, "size": 1}


def _build_histogram(data: pd.DataFrame, spec: PlotSpec) -> go.Figure:
    """Histogram of `x` (default) or `y`. The resolver picks `kind=histogram`
    when only one of x/y is bound on a dynamic spec — this builder honors
    whichever side is set. `showlegend=False` because there's only one trace
    and plotly's default "trace 0" label adds no information.

    Binning precedence: an explicit `spec.bins` (user override) wins; else
    integer-valued small-span columns get per-integer bins (see
    `_integer_bins`); else plotly auto-bins.
    """
    if spec.x is None and spec.y is None:
        raise ValueError("histogram requires `x` or `y`")
    axis = "x" if spec.x is not None else "y"
    col = spec.x if axis == "x" else spec.y
    kwargs: dict = {axis: data[col], "showlegend": False}
    if spec.bins:
        kwargs[f"nbins{axis}"] = spec.bins
    else:
        ibins = _integer_bins(data[col])
        if ibins is not None:
            kwargs[f"{axis}bins"] = ibins
    return go.Figure([go.Histogram(**kwargs)])


# --- scatter + hue rules --------------------------------------------------

# Hue color convention, split by whether the hue column is numeric:
#   - non-numeric: split per category. ≤budget distinct render as discrete
#     slots; past the budget the long tail folds into a single `(other)`
#     bucket (see `_collapse_categorical`) rather than erroring.
#   - numeric: ≤30 distinct → greyscale ramp (preserves ordering); >30 →
#     continuous Viridis colorscale. Numeric hue is never collapsed.
# `_HUE_PALETTE_MAX` is 10 to align with `frontend/src/styles.css`'s `--cat-*`
# tokens (and matplotlib's tab10) so plotly's colorway and our explicit-color
# path produce identical hexes for ≤10 distinct values.
_HUE_PALETTE_MAX = 10         # ≤10 non-numeric, no color_map → plotly --cat-* colorway
_HUE_GREYSCALE_MAX = 30       # ≤30 numeric → greyscale ramp; above → Viridis
_VIRIDIS_NAME = "Viridis"     # >30 numeric → continuous colorscale

# Collapse budget for a *non-numeric* hue: past this many distinct values we
# stop trying to give every category its own slot and fold the long tail into
# a single `(other)` bucket (see `_collapse_categorical`). Set equal to the
# greyscale ceiling so behavior at ≤30 distinct is exactly as before — the
# collapse only changes what used to be a hard 422 (>30 non-numeric). Color
# distinguishability is already gone well before 30 distinct hues; the budget
# is about "show something useful," not "show everything."
_HUE_COLOR_BUDGET = _HUE_GREYSCALE_MAX


def _collapse_categorical(
    labels: pd.Series,
    *,
    budget: int,
    weights: pd.Series | None = None,
) -> tuple[pd.Series, list, bool]:
    """Fold a categorical series down to its top-`budget` values, replacing
    the long tail with a single `(other)` bucket.

    Ranking is by total `weights` per category when supplied (so a weighted
    bar keeps the categories carrying the most synapses, not the most rows),
    else by row count. Returns `(mapped, kept, collapsed)`:

      - `mapped`  — `labels` with every non-surviving value rewritten to
        `OTHER_LABEL`. Nulls pass through untouched: "missing" and "below the
        cut" are different signals and must not merge (they get NULL_COLOR vs
        OTHER_COLOR downstream).
      - `kept`    — the surviving labels in rank order (highest first), as
        strings. Drives `rank_ordered_color_map` so the most prominent
        category gets the most separable color.
      - `collapsed` — True iff at least one value was folded into `(other)`.

    No-op (returns `labels` unchanged, `collapsed=False`) when the distinct
    non-null count is already within budget.
    """
    non_null = labels.dropna()
    if weights is not None:
        ranked = (
            pd.to_numeric(weights, errors="coerce")
            .groupby(labels, dropna=True)
            .sum()
            .sort_values(ascending=False)
        )
    else:
        ranked = non_null.value_counts(dropna=True)
    distinct = list(ranked.index)
    if len(distinct) <= budget:
        return labels, [str(v) for v in distinct], False
    kept = [str(v) for v in distinct[:budget]]
    kept_set = set(distinct[:budget])
    mapped = labels.where(labels.isna() | labels.isin(kept_set), other=OTHER_LABEL)
    return mapped, kept, True


def _scale_size(values: pd.Series, lo_px: float = 4.0, hi_px: float = 20.0) -> pd.Series:
    """Scale a numeric column linearly into [lo_px, hi_px] for marker.size.
    NaN / non-numeric → median size. Constant column → all rows at hi_px so
    the dimension still renders distinctly."""
    s = pd.to_numeric(values, errors="coerce")
    finite = s.dropna()
    if finite.empty:
        return pd.Series([hi_px] * len(values), index=values.index)
    lo, hi = float(finite.min()), float(finite.max())
    if hi <= lo:
        return pd.Series([hi_px] * len(values), index=values.index)
    fill = lo  # NaN → smallest size
    return ((s.fillna(fill) - lo) * (hi_px - lo_px) / (hi - lo)) + lo_px


def _build_scatter(data: pd.DataFrame, spec: PlotSpec) -> go.Figure:
    if spec.x is None or spec.y is None:
        raise ValueError("scatter plot requires both `x` and `y`")
    hue = _resolve_hue(spec)
    customdata_all = _customdata(data)

    # Default radius matches `_build_stripplot`'s `POINT_SIZE` so the analytics
    # rail's two density-style plots read with a consistent dot weight.
    # Bound `size` swaps the scalar for a per-point series via `_scale_size`.
    marker_size: pd.Series | float = 4.0
    if spec.size and spec.size in data.columns:
        marker_size = _scale_size(data[spec.size])

    fig = go.Figure()
    if hue is None or hue not in data.columns:
        marker = {"size": marker_size if not isinstance(marker_size, float) else marker_size}
        # Single trace with no hue split → no legend (auto-named "trace 0"
        # otherwise). Hue branches below keep the legend per-trace.
        fig.add_trace(go.Scatter(
            x=data[spec.x], y=data[spec.y],
            mode="markers", marker=marker,
            customdata=customdata_all,
            showlegend=False,
        ))
        return fig

    hue_col = data[hue]
    is_numeric = pd.api.types.is_numeric_dtype(hue_col)

    # When the resolver populated a universe-pinned color_map (cell-type
    # column case), the non-numeric path below uses it for `marker.color`.
    # The map's NULL_LABEL key is NULL_COLOR, so missing-bucket coloring is
    # automatic.
    color_map = spec.color_map

    if not is_numeric:
        # Non-numeric hue → one trace per category. Past the color budget we
        # fold the long tail into a single `(other)` bucket rather than 422-ing
        # (color distinguishability is gone well before 30 hues anyway). Once
        # we're dropping categories, the universe-pinned color_map's cross-plot
        # stability is already lost, so switch to a rank-ordered palette that
        # gives the most prominent surviving categories the most separable
        # colors.
        mapped, kept, collapsed = _collapse_categorical(hue_col, budget=_HUE_COLOR_BUDGET)
        if collapsed:
            data = data.assign(**{hue: mapped})
            hue_col = data[hue]
            color_map = rank_ordered_color_map(kept)
        n_unique = int(hue_col.nunique(dropna=False))
        # No traceable color_map and >10 distinct → an HSL palette so 11–30
        # labels stay distinct without reading as an ordered gradient. ≤10
        # with no color_map falls through to plotly's `--cat-*` colorway.
        palette = (
            _categorical_palette(n_unique)
            if color_map is None and n_unique > _HUE_PALETTE_MAX
            else None
        )
        for i, (value, sub) in enumerate(data.groupby(hue_col.fillna(NULL_LABEL), dropna=False)):
            label = NULL_LABEL if pd.isna(value) else str(value)
            sub_marker_size = marker_size.loc[sub.index] if hasattr(marker_size, "loc") else marker_size
            marker: dict = {"size": sub_marker_size}
            if color_map is not None:
                marker["color"] = color_map.get(label, NULL_COLOR)
            elif palette is not None:
                marker["color"] = palette[i]
            fig.add_trace(go.Scatter(
                x=sub[spec.x], y=sub[spec.y],
                mode="markers", name=label,
                marker=marker,
                customdata=sub["root_id"].astype(str).tolist() if "root_id" in sub.columns else None,
            ))
        return fig

    # Numeric hue.
    n_unique = int(hue_col.nunique(dropna=False))
    if n_unique <= _HUE_GREYSCALE_MAX:
        # ≤30 distinct numeric → a sequential greyscale ramp that preserves
        # visual ordering, useful for discrete-numeric hue like num_soma
        # (0, 1, 2, ...). Never collapsed: dropping middle values would
        # destroy the ordering that's the whole point of showing it.
        ramp = _greyscale_ramp(n_unique)
        for i, (value, sub) in enumerate(data.groupby(hue_col.fillna(NULL_LABEL), dropna=False)):
            label = NULL_LABEL if pd.isna(value) else str(value)
            sub_marker_size = marker_size.loc[sub.index] if hasattr(marker_size, "loc") else marker_size
            fig.add_trace(go.Scatter(
                x=sub[spec.x], y=sub[spec.y],
                mode="markers", name=label,
                marker={"size": sub_marker_size, "color": ramp[i]},
                customdata=sub["root_id"].astype(str).tolist() if "root_id" in sub.columns else None,
            ))
        return fig

    # >30 numeric: single trace, continuous colorscale. The colorbar handles
    # the hue legend visually, so no need for a per-trace legend entry.
    marker = {
        "size": marker_size,
        "color": pd.to_numeric(hue_col, errors="coerce"),
        "colorscale": _VIRIDIS_NAME,
        "showscale": True,
        "colorbar": {"title": {"text": _format_label(hue), "font": {"size": 10}}},
    }
    fig.add_trace(go.Scatter(
        x=data[spec.x], y=data[spec.y],
        mode="markers", marker=marker, showlegend=False,
        customdata=customdata_all,
    ))
    return fig


def _categorical_x_order(x_str: pd.Series, universe: list | None = None) -> list[str]:
    """Case-folded alphabetical order for the x-axis, with the null bucket
    pinned to the end (only when null is actually observed).

    When `universe` is given, every value in it occupies an x-axis slot —
    cell types not present in the current neuron's data still appear as
    empty buckets so the user reads "true zero" instead of "missing data".
    Observed-only values that aren't in the universe are still kept too:
    proofreading drift between the cached universe and the current frame
    shouldn't make a row vanish from the chart.

    When `universe` is None (intrinsic / numeric / synthetic x), only the
    observed values are listed — the universe path doesn't apply.
    """
    observed = list(dict.fromkeys(x_str.tolist()))
    has_null = NULL_LABEL in observed
    if universe:
        keys = {str(v) for v in universe if v is not None and str(v) != NULL_LABEL}
        keys.update(v for v in observed if v != NULL_LABEL)
        ordered = sorted(keys, key=lambda s: s.casefold())
    else:
        ordered = sorted((v for v in observed if v != NULL_LABEL), key=lambda s: s.casefold())
    if has_null:
        ordered.append(NULL_LABEL)
    return ordered


def _build_stripplot(data: pd.DataFrame, spec: PlotSpec) -> go.Figure:
    """One-numeric-axis-by-one-categorical-axis rendered as a jittered point
    cloud per category bucket.

    The user binds `x=cell_type, y=net_size_out` and gets one strip per cell
    type — same category-axis ordering as the bar plot, so a stripplot of
    synapse sizes can sit alongside a bar of synapse counts and the columns
    line up one-to-one. Orientation follows whichever axis is numeric:
    categorical-x/numeric-y draws vertical (categories along x), numeric-x/
    categorical-y draws horizontal (categories along y) — symmetric with the
    bar's y-only horizontal mode so "bind the category to y" consistently
    means "category on y." Hue gets the universe-pinned color_map and renders
    side-by-side strips within each bucket via `boxmode='group'`. Without hue,
    each bucket is its own trace so the universe color_map maps cleanly bucket
    → color (mirrors `_build_bar`'s no-hue branch).

    Implemented on `go.Box` with the box itself made transparent — this is
    the documented plotly idiom for a stripplot. `boxpoints='all'` renders
    every underlying row; `jitter` spreads them across the bucket width so
    dense clusters don't overlap.
    """
    if spec.x is None or spec.y is None:
        raise ValueError("stripplot requires both `x` and `y`")
    hue = _resolve_hue(spec)

    # Orientation off the numeric axis. A numeric x means the categorical
    # axis is y → horizontal strip; otherwise the classic vertical strip.
    horizontal = pd.api.types.is_numeric_dtype(data[spec.x])
    cat_col = spec.y if horizontal else spec.x
    val_col = spec.x if horizontal else spec.y

    HIDDEN_BOX = dict(
        fillcolor="rgba(0,0,0,0)",
        line=dict(color="rgba(0,0,0,0)"),
    )
    # Tuned for dense connectomics distributions: heavy stacking happens at
    # the low end of `net_size` etc., so we lean on transparency + spread to
    # let the density read visually.
    #   - jitter 0.7 (≈ 70% of the bucket width) so points fill the column
    #   - marker.size 5 — big enough that a pale tab20-light cell-type color
    #     still registers on a white background, small enough that dense
    #     buckets stay legible as a cloud
    #   - marker.opacity 0.7 — darkens light tints toward visibility while a
    #     stack of ~2 dots still saturates, preserving the density read
    #   - a thin near-black outline (POINT_LINE_*) gives every dot a defined
    #     edge, so even the palest cell-type colors read on light bg without
    #     touching the universe palette (which has to stay stable across plots)
    POINT_JITTER = 0.7
    POINT_SIZE = 5
    POINT_OPACITY = 0.7
    POINT_LINE_WIDTH = 0.5
    POINT_LINE_COLOR = "rgba(40,40,40,0.55)"
    POINT_LINE = {"width": POINT_LINE_WIDTH, "color": POINT_LINE_COLOR}

    # Median + IQR overlay. A bare stripplot makes central tendency hard to
    # read once a bucket is dense, so we lay a thin near-black box over the
    # dots: Q1–Q3 rectangle with a median tick, and the whisker fences pinned
    # to the quartiles so *no whiskers* draw — the jittered dots already carry
    # the spread and tails, so whiskers would only add ink. Lighter-weight
    # than a violin (which the dots already out-inform) but enough to anchor
    # the eye on the middle of each distribution.
    SUMMARY_COLOR = "rgba(20,20,20,0.85)"
    SUMMARY_WIDTH = 1.3

    def _summary_box(cats, vals, *, offsetgroup: str | None = None) -> go.Box | None:
        """Precomputed median + IQR box for the given (category, value) rows,
        one box per distinct category. Returns None when nothing is numeric.

        `offsetgroup` ties the overlay to a hue trace's slot under
        `boxmode='group'` so it sits on top of *that* hue's points rather than
        getting its own offset; omit it for the no-hue overlay path."""
        cat_series = pd.Series(list(cats)).reset_index(drop=True)
        val_series = pd.to_numeric(
            pd.Series(list(vals)).reset_index(drop=True), errors="coerce"
        )
        frame = pd.DataFrame({"_c": cat_series, "_v": val_series}).dropna(subset=["_v"])
        if frame.empty:
            return None
        q = frame.groupby("_c")["_v"].quantile([0.25, 0.5, 0.75]).unstack()
        order = q.index.tolist()
        q1, med, q3 = q[0.25].tolist(), q[0.5].tolist(), q[0.75].tolist()
        kw: dict = dict(
            q1=q1, median=med, q3=q3, lowerfence=q1, upperfence=q3,
            boxpoints=False, showlegend=False, hoverinfo="skip", whiskerwidth=0,
            line={"color": SUMMARY_COLOR, "width": SUMMARY_WIDTH},
            fillcolor="rgba(0,0,0,0)",
        )
        if offsetgroup is not None:
            kw["offsetgroup"] = offsetgroup
            kw["alignmentgroup"] = "strip"
        if horizontal:
            kw["y"] = order
            kw["orientation"] = "h"
        else:
            kw["x"] = order
        return go.Box(**kw)

    cat_str = data[cat_col].fillna(NULL_LABEL).astype(str)

    fig = go.Figure()
    if hue is None or hue not in data.columns:
        # No hue → one trace per category bucket so the color_map maps cleanly
        # bucket → color. Legend is suppressed because each trace is just
        # a redundant copy of the category-axis label.
        for label, sub in data.assign(_cat=cat_str).groupby("_cat", dropna=False, sort=False):
            color = (
                spec.color_map.get(label, NULL_COLOR)
                if spec.color_map is not None
                else None
            )
            marker: dict = {"size": POINT_SIZE, "opacity": POINT_OPACITY, "line": POINT_LINE}
            if color is not None:
                marker["color"] = color
            fig.add_trace(go.Box(
                name=label,
                showlegend=False,
                boxpoints="all",
                jitter=POINT_JITTER,
                pointpos=0,
                marker=marker,
                customdata=sub["root_id"].astype(str).tolist() if "root_id" in sub.columns else None,
                **_orient_axes([label] * len(sub), sub[val_col], horizontal=horizontal),
                **HIDDEN_BOX,
            ))
        # One overlay across every bucket, added last so it draws on top of
        # the dots. boxmode stays the default "overlay", so it sits at each
        # category's center.
        summary = _summary_box(cat_str, data[val_col])
        if summary is not None:
            fig.add_trace(summary)
    else:
        # Hue → one trace per hue value. `boxmode='group'` side-by-sides them
        # within each bucket so direction=pre and direction=post for the
        # same cell type sit next to each other rather than overlapping.
        hue_str = data[hue].fillna(NULL_LABEL).astype(str)
        for value, sub in data.assign(_cat=cat_str, _hue=hue_str).groupby("_hue", dropna=False, sort=False):
            label = NULL_LABEL if pd.isna(value) else str(value)
            color = (
                spec.color_map.get(label, NULL_COLOR)
                if spec.color_map is not None
                else None
            )
            marker = {"size": POINT_SIZE, "opacity": POINT_OPACITY, "line": POINT_LINE}
            if color is not None:
                marker["color"] = color
            # Explicit offset/alignment groups (keyed by hue) so the median+IQR
            # overlay below can share each hue's slot. Without them plotly
            # offsets grouped boxes by trace order, and the interleaved overlay
            # traces would each claim their own slot and drift off the dots.
            fig.add_trace(go.Box(
                name=label,
                boxpoints="all",
                jitter=POINT_JITTER,
                pointpos=0,
                marker=marker,
                offsetgroup=label,
                alignmentgroup="strip",
                customdata=sub["root_id"].astype(str).tolist() if "root_id" in sub.columns else None,
                **_orient_axes(sub["_cat"], sub[val_col], horizontal=horizontal),
                **HIDDEN_BOX,
            ))
            summary = _summary_box(sub["_cat"], sub[val_col], offsetgroup=label)
            if summary is not None:
                fig.add_trace(summary)
        fig.update_layout(boxmode="group")

    # Order + completeness, identical to the bar: pin the category order, then
    # force every universe slot to render (the spacer surfaces zero-data cell
    # types a strip can't zero-fill). Shared helpers keep the two axes in lock-
    # step. `fill` parks the invisible spacer at an in-range value so it can't
    # stretch the magnitude axis.
    categoryarray = _categorical_x_order(cat_str, spec.x_universe)
    _pin_category_axis(fig, categoryarray, horizontal=horizontal)
    numeric_vals = pd.to_numeric(data[val_col], errors="coerce")
    fill = float(numeric_vals.min()) if bool(numeric_vals.notna().any()) else 0.0
    _force_category_slots(fig, categoryarray, horizontal=horizontal, fill=fill)
    return fig


# Sequential, light-at-zero colorscale for the count/weight heatmap. Viridis
# (used for numeric *hue*) maps zero to dark purple, which would make empty
# crosstab cells read as "some middling value" — wrong signal for a mostly-
# sparse cell-type × cell-type grid. A white→blue ramp keeps zero ≈ blank.
_HEATMAP_COLORSCALE = "Blues"


def _fmt_cell(v: float) -> str:
    """Compact in-cell label for a heatmap value. Counts / synapse sums can be
    large, so abbreviate with k / M to keep the text inside the cell."""
    v = float(v)
    if abs(v) >= 1_000_000:
        return f"{v / 1e6:.1f}M"
    if abs(v) >= 1_000:
        return f"{v / 1e3:.1f}k"
    if v == int(v):
        return str(int(v))
    return f"{v:.1f}"


def _build_heatmap(data: pd.DataFrame, spec: PlotSpec) -> go.Figure:
    """Categorical-x by categorical-y rendered as a 2D-histogram heatmap.

    Each cell is the count of rows in that (x, y) bucket, or — when `weight`
    is bound — the sum of the weight column over the bucket (e.g. total
    synapses per cell-type × cell-type pair rather than partner count). Both
    axes are categorical, so they reuse the same order + completeness logic as
    the bar / stripplot: every universe category gets a row/column, with empty
    pairs shown as explicit zeros rather than silently dropped — so the grid is
    comparable across neurons. Null buckets sort to the end on each axis.
    """
    if spec.x is None or spec.y is None:
        raise ValueError("heatmap requires both `x` and `y`")

    x_str = data[spec.x].fillna(NULL_LABEL).astype(str)
    y_str = data[spec.y].fillna(NULL_LABEL).astype(str)
    use_weight = bool(spec.weight) and spec.weight in data.columns

    frame = pd.DataFrame({"_x": x_str.values, "_y": y_str.values})
    if use_weight:
        frame["_v"] = pd.to_numeric(data[spec.weight], errors="coerce").fillna(0).values
        magnitude = _format_label(spec.weight)
    else:
        frame["_v"] = 1
        magnitude = "count"
    pivot = frame.pivot_table(index="_y", columns="_x", values="_v", aggfunc="sum", fill_value=0)

    # Order + completeness on both axes, via the shared categorical ordering.
    x_order = _categorical_x_order(x_str, spec.x_universe)
    y_order = _categorical_x_order(y_str, spec.y_universe)
    pivot = pivot.reindex(index=y_order, columns=x_order, fill_value=0)

    zvals = pivot.values
    zmax = float(zvals.max()) if zvals.size else 0.0

    fig = go.Figure(go.Heatmap(
        x=x_order,
        y=y_order,
        z=zvals,
        zmin=0,
        colorscale=_HEATMAP_COLORSCALE,
        colorbar={"title": magnitude},
        xgap=1,
        ygap=1,
        # Values are printed in-cell (below); a tooltip would just occlude the
        # grid it's hovering over, so suppress it entirely.
        hoverinfo="skip",
    ))

    # In-cell value labels instead of tooltips. Zeros are left blank — the
    # light cell already reads as empty, and labeling every empty pair on the
    # universe-complete grid would bury the real values under a wall of "0"s.
    # Text flips to white on the darker high-value cells (> half the max) so it
    # stays legible against the top of the Blues ramp.
    annotations = []
    for i, yv in enumerate(y_order):
        for j, xv in enumerate(x_order):
            v = zvals[i][j]
            if v == 0:
                continue
            annotations.append(dict(
                x=xv, y=yv, xref="x", yref="y",
                text=_fmt_cell(v), showarrow=False,
                font={"size": 10, "color": "white" if v > 0.5 * zmax else "#1a1a1a"},
            ))
    fig.update_layout(annotations=annotations)

    # Pin both categorical axes so the grid order is stable across neurons.
    fig.update_xaxes(categoryorder="array", categoryarray=x_order)
    fig.update_yaxes(categoryorder="array", categoryarray=y_order)
    return fig


_BUILDERS = {
    "bar": _build_bar,
    "histogram": _build_histogram,
    "scatter": _build_scatter,
    "stripplot": _build_stripplot,
    "heatmap": _build_heatmap,
}


def _empty_figure_with_message(message: str) -> go.Figure:
    """Placeholder figure when a bound axis has no data to render.

    Why this isn't a 422: the panel is configured correctly — the user
    picked columns, the spec resolved — there's just nothing to show
    because this neuron happens to have no values for the bound column.
    A red error banner is the wrong affordance for "expected absence";
    the placeholder slots into the rail so cross-neuron comparisons stay
    visually intact.
    """
    fig = go.Figure()
    fig.add_annotation(
        text=message,
        xref="paper", yref="paper",
        x=0.5, y=0.5,
        showarrow=False,
        font={"size": 13, "color": "#888"},
        align="center",
    )
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    return fig


# --- depth-axis auto-reversal -------------------------------------------------

# Match column names whose bare suffix carries `depth` as a discrete word —
# e.g. `soma_depth`, `depth`, `pia_depth_um`. Avoids false-positives like
# `depth_class` (still depth-like, ok) or `width` (not a match).
_DEPTH_PATTERN = re.compile(r'(?:^|_)depth(?:$|_)', re.IGNORECASE)


def _is_depth_column(name: str | None) -> bool:
    if not name:
        return False
    bare = name.rsplit(".", 1)[-1]
    return bool(_DEPTH_PATTERN.search(bare))


def _maybe_flip_depth(fig: go.Figure, spec: PlotSpec) -> None:
    """Reverse the y-axis when y is bound to a depth-shaped column so pia
    sits at the top, matching the anatomical convention. Only the y-axis
    flips — flipping the x-axis would just reverse reading order without
    aiding interpretation, so a horizontal histogram of `soma_depth` keeps
    its natural left-to-right (pia → white matter) layout.
    """
    if _is_depth_column(spec.y):
        fig.update_yaxes(autorange="reversed")


# Bare-name allowlist of non-depth spatial columns. Mirrors the column
# families emitted by spatial providers (see services/spatial/cortex.py).
# Depth-shaped columns are matched separately via `_is_depth_column`.
# Everything here is in µm, same unit as depth — so a scaleratio of 1
# across any pair (tangential × depth, radial × tangential, etc.) is
# dimensionally honest.
_SPATIAL_BARE_NAMES = frozenset({
    "soma_x", "soma_z",
    "radial_dist_root_soma",
})


def _is_spatial_column(name: str | None) -> bool:
    """Classify a column reference as spatial (µm-valued).

    True for depth-shaped columns (`soma_depth`, `median_syn_depth_*`),
    tangential columns (`soma_x`, `soma_z`), and radial-distance columns
    (`radial_dist_root_soma`). Decoration-table prefixes (`<table>.<col>`)
    are stripped before classification — same convention as
    `_is_depth_column`.
    """
    if not name:
        return False
    bare = name.rsplit(".", 1)[-1]
    if _is_depth_column(bare):
        return True
    return bare in _SPATIAL_BARE_NAMES


def _apply_equal_axes_if_spatial(fig: go.Figure, spec: PlotSpec) -> None:
    """Force 1:1 pixel-aspect when both axes plot µm-valued quantities.

    Without this, Plotly fits the figure box and stretches differently
    per panel, so a `soma_x × soma_z` scatter looks oval in a wide panel
    and elongated in a tall one — visually misleading for any
    morphology / topography reading. With scaleanchor + scaleratio=1,
    one micron on x reads as one micron on y, so the data's actual
    shape is preserved.

    Only applied to scatter (where aspect ratio carries spatial
    meaning). Bar / histogram / stripplot have categorical or count
    axes where aspect ratio is irrelevant. Cross-family pairs
    (e.g. tangential × depth) are honored too — cortex is wider than
    deep, and showing that honestly is the point. Users have the
    panel-expand button when they need more room.
    """
    if spec.kind != "scatter":
        return
    if not (_is_spatial_column(spec.x) and _is_spatial_column(spec.y)):
        return
    fig.update_yaxes(scaleanchor="x", scaleratio=1)


# Depth-guide styling. Subtle gray lines + slightly stronger labels so the
# guides read as background context — the data points should remain the
# visual focus. `dash="dot"` distinguishes layer boundaries from a chart's
# normal axis gridlines (solid).
_DEPTH_LINE_COLOR = "rgba(120, 120, 120, 0.45)"
_DEPTH_LABEL_COLOR = "rgba(120, 120, 120, 0.95)"


def _target_oriented_position(
    nq: NeuronQuery, spatial_provider
) -> dict[str, float] | None:
    """Compute the target (root) neuron's soma position in oriented coords.

    Returns `{soma_depth, soma_x, soma_z}` (all µm) or None when either the
    soma position isn't available (soma table missing / target not in the
    soma table) or the provider doesn't expose an oriented frame. Callers
    degrade silently — the marker is a nicety, not load-bearing.

    Delegates to the provider's `target_oriented_position` when available
    (cortex defines one); other providers don't have a depth/tangential
    triple, so the marker isn't rendered for them.
    """
    target_fn = getattr(spatial_provider, "target_oriented_position", None)
    if target_fn is None:
        return None
    pos = nq.soma_summary().get("soma_pt_position")
    if pos is None:
        return None
    return target_fn(pos)


# Reference-marker styling for the cell-position glyph. Black on light
# backgrounds, semi-transparent so it reads as a guide rather than a
# data point. `circle-open` keeps the inside transparent so it doesn't
# obscure data points sitting at the same coordinate.
_CELL_MARKER_COLOR = "rgba(0, 0, 0, 0.85)"
_CELL_MARKER_SIZE = 14
_CELL_MARKER_LINE_WIDTH = 1.2


def _axis_target_value(
    col: str | None, target_pos: dict[str, float] | None
) -> tuple[float | None, str | None]:
    """Return `(value, kind)` for a bound axis when the target neuron has
    an analogue in the oriented frame.

    `kind` is the column family — `"depth"` for any depth-shaped column
    (`soma_depth`, `median_syn_depth_out`, ...), `"soma_x"` / `"soma_z"`
    for the tangential axes. Used by the marker code to label its hover
    string and by the SPA-side gate to decide whether to show the toggle.

    Decoration columns (`<table>.<col>`) are stripped to their bare name
    before classification — same convention as `_is_depth_column`.
    """
    if not col or not target_pos:
        return None, None
    bare = col.rsplit(".", 1)[-1]
    if _is_depth_column(bare):
        return target_pos["soma_depth"], "depth"
    if bare == "soma_x":
        return target_pos["soma_x"], "soma_x"
    if bare == "soma_z":
        return target_pos["soma_z"], "soma_z"
    return None, None


def _apply_cell_position_marker(
    fig: go.Figure,
    spec: PlotSpec,
    target_pos: dict[str, float] | None,
) -> None:
    """Annotate the chart with the target neuron's own location.

    Per axis, classifies the bound column against the cell's oriented
    coords:
      - depth-shaped (`soma_depth`, `median_syn_depth_*`) → cell's soma_depth
      - `soma_x` → cell's soma_x
      - `soma_z` → cell's soma_z

    Then:
      - **Both axes mappable** → single open black circle at the target's
        coordinate. For an `soma_x` × `soma_z` scatter this marks the
        cell's actual position in the cortex-flat plane; for a
        `soma_depth` × `median_syn_depth_out` scatter it sits on the
        diagonal at (target_depth, target_depth) and reads as a depth
        reference rather than a topographic location (per the SPA
        tooltip on the toggle).
      - **One axis mappable** → thin black dashed line at the target's
        value on that axis (hline if y is the spatial axis, vline if x).
      - **Neither** → no-op.

    No-op when `target_pos` is None. Lines / markers live on
    `layer="below"` so data traces remain the visual focus.
    """
    if target_pos is None:
        return
    x_val, x_kind = _axis_target_value(spec.x, target_pos)
    y_val, y_kind = _axis_target_value(spec.y, target_pos)
    if x_val is None and y_val is None:
        return

    if x_val is not None and y_val is not None:
        # Both axes spatial. Open circle keeps the glyph from obscuring
        # data points at the same coordinate. Hover names the axes —
        # cleaner than the raw values alone, especially for the diagonal
        # case where the two coords numerically equal each other.
        fig.add_trace(go.Scatter(
            x=[x_val],
            y=[y_val],
            mode="markers",
            marker={
                "symbol": "circle-open",
                "size": _CELL_MARKER_SIZE,
                "color": _CELL_MARKER_COLOR,
                "line": {"width": _CELL_MARKER_LINE_WIDTH, "color": _CELL_MARKER_COLOR},
            },
            name="cell soma",
            showlegend=False,
            hovertemplate=(
                f"cell soma<br>{x_kind}: {x_val:.1f}<br>{y_kind}: {y_val:.1f}<extra></extra>"
            ),
        ))
        return

    line_kwargs = dict(
        color=_CELL_MARKER_COLOR,
        width=_CELL_MARKER_LINE_WIDTH,
        dash="dash",
    )
    if y_val is not None:
        fig.add_hline(y=y_val, line=line_kwargs, layer="below")
    else:
        fig.add_vline(x=x_val, line=line_kwargs, layer="below")


def _apply_depth_guides(
    fig: go.Figure,
    spec: PlotSpec,
    depth_range: list[float] | None,
    layer_boundaries: list[float] | None,
    layer_names: list[str] | None,
) -> None:
    """Per-datastack background guides on depth-axis plots. Two effects:

    1. **Range fix.** When `depth_range` is set, the depth axis (whichever
       of x or y is bound to a depth-shaped column) is pinned to that
       range — different neurons / different mat versions render in a
       shared coordinate system instead of each chart auto-fitting its
       own data extent.
    2. **Layer guides.** Each value in `layer_boundaries` becomes a
       dotted background line on the depth axis; `layer_names` (if
       supplied) annotates the regions between boundaries with
       cortical-layer labels (L1 / L2/3 / L4 / ...).

    No-op when both `depth_range` and `layer_boundaries` are absent, or
    when neither axis is bound to a depth column. Y-axis depth and x-axis
    depth are handled symmetrically — though the `_maybe_flip_depth` flip
    only applies on the y side, the range-pin here reverses the y-axis
    range tuple to preserve pia-on-top, and overrides any prior
    `autorange="reversed"`.
    """
    if not depth_range and not layer_boundaries:
        return
    x_is_depth = _is_depth_column(spec.x)
    y_is_depth = _is_depth_column(spec.y)
    if not x_is_depth and not y_is_depth:
        return

    # Build per-axis update dicts. `showgrid=False` + `zeroline=False`
    # suppress the default tick gridlines on the depth axis — the dotted
    # layer-boundary lines below serve the same "horizontal reference"
    # role, so leaving the regular grid on creates two parallel sets of
    # near-horizontal lines that read as visual noise. Tick labels stay
    # so the numeric scale remains readable.
    #
    # Range pin. y-axis range tuple is reversed (`[hi, lo]`) so plotly
    # renders pia at top while overriding any prior `autorange="reversed"`
    # — setting `range` already overrides autorange in plotly, but we
    # also pass `autorange=False` to be explicit.
    y_update: dict = {"showgrid": False, "zeroline": False}
    x_update: dict = {"showgrid": False, "zeroline": False}
    if depth_range and len(depth_range) == 2:
        lo, hi = float(depth_range[0]), float(depth_range[1])
        if y_is_depth:
            y_update["range"] = [hi, lo]
            y_update["autorange"] = False
        if x_is_depth:
            x_update["range"] = [lo, hi]
            x_update["autorange"] = False
    if y_is_depth:
        fig.update_yaxes(**y_update)
    if x_is_depth:
        fig.update_xaxes(**x_update)

    # Boundary lines. `layer="below"` puts them behind data traces so
    # bars / strips / scatter dots remain the visual focus.
    if layer_boundaries:
        for boundary in layer_boundaries:
            if y_is_depth:
                fig.add_hline(
                    y=float(boundary),
                    line=dict(color=_DEPTH_LINE_COLOR, width=1, dash="dot"),
                    layer="below",
                )
            if x_is_depth:
                fig.add_vline(
                    x=float(boundary),
                    line=dict(color=_DEPTH_LINE_COLOR, width=1, dash="dot"),
                    layer="below",
                )

    # Layer-name annotations at each region's midpoint. Only meaningful
    # when both `depth_range` (to bound the first/last region) and
    # `layer_names` are supplied. `layer_names[i]` labels the region
    # whose bottom is `layer_boundaries[i]`; trailing regions without a
    # name (e.g. white matter below L6) are simply unlabeled.
    if depth_range and layer_boundaries and layer_names:
        edges = [float(depth_range[0])] + [float(b) for b in layer_boundaries] + [float(depth_range[1])]
        for i, name in enumerate(layer_names):
            if i + 1 >= len(edges):
                break
            top, bottom = edges[i], edges[i + 1]
            mid = (top + bottom) / 2.0
            if y_is_depth:
                fig.add_annotation(
                    xref="paper", yref="y",
                    x=0.005, y=mid,
                    text=name, showarrow=False,
                    font=dict(size=10, color=_DEPTH_LABEL_COLOR),
                    xanchor="left", yanchor="middle",
                )
            elif x_is_depth:
                fig.add_annotation(
                    xref="x", yref="paper",
                    x=mid, y=0.99,
                    text=name, showarrow=False,
                    font=dict(size=10, color=_DEPTH_LABEL_COLOR),
                    xanchor="center", yanchor="top",
                )


# --- unified frame + direction-scope helpers ---------------------------------

# Direction-class values written into the synthetic `direction` column on the
# unified frame. The SPA exposes this as a hue-bind option so the user can
# color points by which side of the connection the partner sits on. Labels
# match the panel's scope picker terminology — `in only` / `out only` are
# the strict-single-direction buckets, `reciprocal` is the both-direction
# bucket. With the panel scope set to `both` (no row filter), binding hue
# to `direction` reproduces the per-axis scope distinction in color rather
# than as a row filter.
_DIRECTION_IN_ONLY = "in only"      # n_syn_in > 0, n_syn_out == 0
_DIRECTION_OUT_ONLY = "out only"    # n_syn_out > 0, n_syn_in == 0
_DIRECTION_RECIP = "reciprocal"     # both > 0


def _attach_lookup_columns(
    df: pd.DataFrame,
    keys: pd.Series,
    lookup: dict[int, dict],
    *,
    drop: set[str] | None = None,
    keep: set[str] | None = None,
    ensure: set[str] | None = None,
) -> None:
    """Materialize a `{key: {column: value}}` lookup as columns on `df`.

    Replaces one `df[key_col].map(lambda k: lookup.get(k, {}).get(col))`
    per attached column. That did `n_rows × n_columns` dict lookups
    routed through pandas' per-element callback machinery, and re-derived
    the int64 key column on every one of them. Here the row dict is
    resolved once per row and each column is filled with a single tight
    pass, so the dictionary work drops to `n_rows` lookups total.

    Column order is the lookup's first-seen key order — the previous code
    iterated a `set`, i.e. no defined order at all.

    Each column is assigned as a plain Python list so pandas applies the
    same dtype inference `Series.map` did — an all-present integer
    column stays int64, one with gaps becomes float64/NaN, strings stay
    object. Pivoting the lookup through `DataFrame.from_dict` instead
    would *not* be equivalent: it coerces `1` to `1.0` on any column with
    a missing entry even under `dtype=object`, and both plot-kind
    auto-selection and the histogram binner read these dtypes back.

    `drop` removes columns from the attach set; `keep` restricts it;
    `ensure` names columns that must exist even when no row supplies them
    (attached as all-``None``).
    """
    ensure = ensure or set()
    if not lookup:
        for col in sorted(ensure):
            df[col] = None
        return

    rows = [lookup.get(key) for key in keys.to_numpy()]
    columns: list[str] = []
    seen: set[str] = set()
    for row in lookup.values():
        for col in row:
            if col in seen:
                continue
            seen.add(col)
            if drop and col in drop:
                continue
            if keep is not None and col not in keep:
                continue
            columns.append(col)

    for col in columns:
        df[col] = pd.Series(
            [None if row is None else row.get(col) for row in rows],
            index=df.index,
        )
    for col in sorted(ensure.difference(columns)):
        df[col] = None


def _direction_classes(df: pd.DataFrame) -> np.ndarray:
    """Direction-class bucket per row of the unified partners frame.

    Vectorized replacement for a `df.apply(..., axis=1)` that built a
    Series per row — on a 5K-partner frame that dominated the plot's
    frame-build time.

    Semantics preserved exactly: a missing column, a null, and a zero all
    mean "no synapses in that direction" (the old code's `row.get(c) or 0`
    treated None as 0, and NaN failed the subsequent `> 0` test).
    Returns an object array of plain `str` so the column's dtype matches
    what `apply` produced and downstream categorical handling is
    unchanged.
    """
    def _positive(column: str) -> np.ndarray:
        if column not in df.columns:
            return np.zeros(len(df), dtype=bool)
        values = pd.to_numeric(df[column], errors="coerce")
        return values.fillna(0).to_numpy(dtype="float64") > 0

    has_in = _positive("n_syn_in")
    has_out = _positive("n_syn_out")
    choices = np.array(
        [_DIRECTION_RECIP, _DIRECTION_IN_ONLY, _DIRECTION_OUT_ONLY], dtype=object
    )
    return choices[np.where(has_in & has_out, 0, np.where(has_in, 1, 2))]


def _apply_scope_filter(df: pd.DataFrame, scope: str) -> pd.DataFrame:
    """Filter the unified frame by panel-level direction scope.

    `scope`:
      - "input"      → rows where the partner gives input (`n_syn_in > 0`).
                       Loose: includes reciprocal partners.
      - "output"     → rows where the partner receives output (`n_syn_out > 0`).
                       Loose: includes reciprocal partners.
      - "reciprocal" → strict intersection (`n_syn_in > 0 AND n_syn_out > 0`).
                       Equivalent to the legacy `x_scope=post + y_scope=pre`
                       composition, but explicit.
      - "both"       → no filter (the canonical population — every partner).

    The reason "both" and "reciprocal" are distinct: with `direction` bound
    to hue, "both" gives the population view colored by direction class;
    "reciprocal" zooms in on the reciprocal subset alone.
    """
    if scope == "input":
        return df[df["n_syn_in"].fillna(0) > 0]
    if scope == "output":
        return df[df["n_syn_out"].fillna(0) > 0]
    if scope == "reciprocal":
        return df[(df["n_syn_in"].fillna(0) > 0) & (df["n_syn_out"].fillna(0) > 0)]
    return df


def _build_unified_frame(nq: NeuronQuery) -> pd.DataFrame:
    """Mirror the SPA's `unifyPartners` server-side: one row per unique
    partner root_id, `num_syn` split into `n_syn_in` / `n_syn_out`, and each
    `synapse_aggregation_rules` column split into `<name>_in` / `<name>_out`
    with null in the missing direction.

    Lets dynamic plots reach across both directions on a single row — e.g.
    scatter `n_syn_in` vs `n_syn_out` with `hue = cell_type` to find
    reciprocal partners stratified by class.

    Implementation note: a vectorized outer merge on `root_id`. Earlier
    versions iterated `pout`/`pin` row-by-row (`iterrows()`) which scaled
    poorly — at 5K partners the per-request cost was tens of ms, at 20K
    seconds. The merge is O(n) in C; rule columns left as NaN where the
    partner is missing in that direction (`pd.merge` semantics) match the
    SPA-side unifier (`unify.ts:48,76`), since averages of nothing are
    not zero.
    """
    pin = nq.partners_in()
    pout = nq.partners_out()
    rule_names = list(nq.synapse_aggregation_rules.keys())

    if pin.empty and pout.empty:
        return pd.DataFrame(columns=["root_id", "n_syn_out", "n_syn_in"])

    def _renamed(df: pd.DataFrame, suffix: str) -> pd.DataFrame:
        # Map raw partner-frame columns to the unified frame's
        # direction-suffixed names. Drops any unrelated columns so the
        # merge doesn't pull in stragglers from upstream changes.
        rename_map = {"num_syn": f"n_syn_{suffix}"}
        for name in rule_names:
            if name in df.columns:
                rename_map[name] = f"{name}_{suffix}"
        keep = ["root_id"] + [rename_map[k] for k in rename_map]
        return df.rename(columns=rename_map)[keep]

    if pout.empty:
        merged = _renamed(pin, "in").copy()
        merged["n_syn_out"] = 0
        for name in rule_names:
            merged[f"{name}_out"] = pd.NA
    elif pin.empty:
        merged = _renamed(pout, "out").copy()
        merged["n_syn_in"] = 0
        for name in rule_names:
            merged[f"{name}_in"] = pd.NA
    else:
        merged = pd.merge(
            _renamed(pout, "out"),
            _renamed(pin, "in"),
            on="root_id",
            how="outer",
        )
        # Synapse counts get a real 0 (the partner exists but contributes
        # zero synapses on this side); rule columns stay NaN.
        merged["n_syn_out"] = merged["n_syn_out"].fillna(0)
        merged["n_syn_in"] = merged["n_syn_in"].fillna(0)

    merged["n_syn_out"] = merged["n_syn_out"].astype(int)
    merged["n_syn_in"] = merged["n_syn_in"].astype(int)
    merged["root_id"] = merged["root_id"].astype(int)
    return merged.reset_index(drop=True)


# ----- resolver ---------------------------------------------------------------

def resolve_plot(
    *,
    spec: PlotSpec,
    nq: NeuronQuery | None = None,
    ft_query=None,
    decoration_tables: list[str] | None,
    column_override: str | None,
    bindings: dict[str, str | None] | None = None,
    client_factory,
    spatial_provider=None,
    cell_filters: list[CellFilter] | None = None,
    show_cell_depth: bool = True,
    seed: dict | None = None,
) -> dict:
    """Materialize `spec.data_query` against the supplied row context
    (with optional decoration), dispatch to the kind-specific builder,
    return Plotly figure JSON.

    Exactly one of ``nq`` (NeuronQuery — partners frames) or ``ft_query``
    (FeatureTableQuery — feature parquet) must be supplied, matching
    ``spec.data_query.source``. The two contexts share an informal
    interface (``datastack``, ``mat_version``, ``key_column``) so the
    rest of this function can branch only at the points where the
    asymmetry matters (frame source; whether to run the partner-side
    decoration merge / spatial features / cell-marker pass).

    Two override paths:
      - Legacy `column_override` — drops onto `spec.x` (single-axis column-
        bound plots).
      - `bindings: {x?, y?, hue?, size?, weight?}` — preferred. For dynamic
        specs (`spec.dynamic=True`), `kind` auto-resolves from bound axes:
        x AND y → scatter; one axis with non-numeric x or weight bound →
        bar; one axis with numeric x and no weight → histogram. Static specs
        still use their declared kind; bindings just override the channels.

    `bindings` wins when present; `column_override` is honored only when
    `bindings` doesn't supply an `x`. This keeps existing callers working.
    """
    source = spec.data_query.source
    if source == "embedding_cells":
        if ft_query is None:
            raise ValueError(
                "resolve_plot: source 'embedding_cells' requires ft_query."
            )
        if nq is not None:
            raise ValueError(
                "resolve_plot: source 'embedding_cells' is incompatible with nq; "
                "pass only ft_query."
            )
        # The feature-table frame is decoration-merged inside ft_query.frame()
        # — the partners-frame decoration path below is skipped for this source.
        with timer("load_feature_table_frame"):
            df = ft_query.frame(decoration_tables=decoration_tables or []).copy()

        # Connectivity-seed projection: when a seed root_id is set, derive
        # per-cell `seed_*` columns from the seed's cached connectivity
        # bundle and left-join by cell_id. Skipped silently for cells with
        # unresolved cell_id (treated as "not a partner"). The seed's
        # mat_version defaults to the request's mat_version when not given.
        if seed and seed.get("root_id") is not None and not df.empty:
            from .datastack_config import load_datastack_config
            from .seed import seed_columns
            seed_mv = seed.get("mat_version", ft_query.mat_version)
            cfg = load_datastack_config(ft_query.datastack)
            with timer("seed_columns"):
                seed_df = seed_columns(
                    client_factory=client_factory,
                    cfg=cfg,
                    datastack=ft_query.datastack,
                    mat_version=seed_mv,
                    seed_root_id=int(seed["root_id"]),
                    cell_ids=df["cell_id"].astype("int64").tolist(),
                )
            # Left-join by cell_id. seed_df's index is cell_id (int64); the
            # frame's `cell_id` column is also int-coerced upstream by
            # FeatureTableQuery, so the merge is one-shot. Missing cells
            # are not possible — seed_columns emits one row per input
            # cell_id with informative-absence defaults — but we still use
            # a left join to be defensive.
            df = df.join(seed_df, on="cell_id", how="left")
    else:
        if nq is None:
            raise ValueError(
                f"resolve_plot: source {source!r} requires nq."
            )
        if source == "partners_in":
            df = nq.partners_in().copy()
        elif source == "partners_out":
            df = nq.partners_out().copy()
        else:  # partners_both — unified frame spanning both directions
            with timer("build_unified_frame"):
                df = _build_unified_frame(nq)
            # Synthetic 'direction' column on the unified frame so the SPA can
            # bind hue to it; values are the direction-class buckets ('in only',
            # 'out only', 'reciprocal'). With panel scope=both, this lets the
            # user split a single chart by direction visually.
            if not df.empty:
                df["direction"] = _direction_classes(df)

    # Single row-context handle for everything downstream that previously
    # reached for `nq.datastack` / `nq.mat_version`. Both contexts expose
    # the same field names; spatial / soma-only attributes are still
    # read from `nq` directly inside the partner-frame branches below.
    ctx = nq if nq is not None else ft_query

    # Merge legacy + new override paths into a single bindings map.
    bindings = bindings or {}
    bound = {
        "x": bindings.get("x") if bindings.get("x") is not None else (column_override or spec.x),
        "y": bindings.get("y") if bindings.get("y") is not None else spec.y,
        "hue": bindings.get("hue") if bindings.get("hue") is not None else _resolve_hue(spec),
        "size": bindings.get("size") if bindings.get("size") is not None else spec.size,
        "weight": bindings.get("weight") if bindings.get("weight") is not None else spec.weight,
    }
    # Panel-level scope filter (only meaningful on the unified frame). One
    # picker per panel applied uniformly to every channel, instead of the
    # legacy per-axis pair (x_scope + y_scope) that AND-composed:
    #   - "input"      — rows where the partner gives input (loose).
    #   - "output"     — rows where the partner receives output (loose).
    #   - "reciprocal" — strict intersection (both directions present).
    #   - "both"       — no filter; binding `hue=direction` recovers the
    #                    direction split visually on a single chart.
    scope = (bindings.get("scope") or "both") if bindings else "both"
    if source == "partners_both" and not df.empty:
        df = _apply_scope_filter(df, scope)
    # Kind auto-pick for dynamic specs is deferred until after the decoration
    # merge — we need to know whether `bound["x"]` is numeric on the resolved
    # frame to choose between histogram (numeric x → bin & count) and bar
    # (categorical x → discrete groups). Static specs keep their declared kind.
    spec = spec.model_copy(update={
        "x": bound["x"],
        "y": bound["y"],
        "hue": bound["hue"],
        "size": bound["size"],
        "weight": bound["weight"],
        "color": None,  # consumed; resolver works off `hue` now.
    })

    # Auto-extend decoration_tables to cover every table referenced by a cell
    # filter — the user's intent is "filter by these columns", they shouldn't
    # also have to remember to load the table. Two prefixes are skipped:
    # the feature_table_id (when source=embedding_cells) carries parquet
    # columns natively, and the synthetic "nucleus" prefix is added by
    # FeatureTableQuery from the universe cache — neither is a decoration.
    cell_filters = cell_filters or []
    decoration_tables = list(decoration_tables or [])
    embedding_ft_id = (
        ft_query.feature_table.id if ft_query is not None else None
    )
    for f in cell_filters:
        if f.table == embedding_ft_id:
            continue
        if f.table == "nucleus":
            continue
        if f.table == "seed":
            # Connectivity-seed pseudo-table — joined via seed_columns,
            # not a CAVE decoration.
            continue
        if f.table not in decoration_tables:
            decoration_tables.append(f.table)

    served: dict[int, dict] = {}
    # Partner-frame decoration merge: keyed on root_id, drives the partner-
    # decoration columns + spatial features + cell-marker pass below. The
    # embedding_cells path has already merged decoration columns inside
    # FeatureTableQuery.frame(), so this branch is skipped wholesale there.
    needs_decoration = nq is not None and bool(nq.soma_table or decoration_tables)
    # Hoisted once. Every attachment below (decorations, intrinsic spatial
    # features, per-direction spatial features) keys on the int64 root_id;
    # the previous code re-ran `df["root_id"].astype(int)` inside each of
    # ~30 per-column expressions, which on a 5K-partner frame is 30 full
    # casts of the same column.
    root_ids_int = (
        df["root_id"].astype("int64") if "root_id" in df.columns else None
    )
    if needs_decoration:
        from .decoration import lookup_decorations
        # Pass the datastack's soma_table so num_soma / cell_id columns are
        # available as bar-plot grouping targets. The SWR machinery means
        # the second request hits the cached soma snapshot instantly.
        with timer("lookup_decorations"):
            served, _groups, _reval = lookup_decorations(
                client_factory=client_factory,
                ds=nq.datastack,
                mat_version=nq.mat_version,
                soma_table=nq.soma_table,
                soma_root_id_column=nq.soma_root_id_column,
                root_ids=(
                    root_ids_int.tolist() if root_ids_int is not None else []
                ),
                decoration_tables=decoration_tables or [],
            )
        # Each served record's keys are namespaced as `<table>.<col>` for
        # decoration_tables and bare for the soma group (`num_soma`, `cell_id`).
        # Materialize them as columns.
        # `pt_position` is internal scaffolding for the spatial computation
        # below — drop it from the column materialization so it doesn't leak
        # into the figure as an array-valued column.
        if served and root_ids_int is not None:
            with timer("attach_decoration_columns"):
                _attach_lookup_columns(
                    df,
                    root_ids_int,
                    served,
                    drop={"pt_position"},
                )

    # Apply cell filters AFTER decoration columns are materialized — predicates
    # reference `<table>.<col>` which only exists post-merge. Stash the pre/post
    # counts so the SPA can show "N / M cells" under the analytics rail.
    pre_filter_count = int(len(df))
    if cell_filters:
        with timer("apply_cell_filters"):
            df = _apply_cell_filters(df, cell_filters)
    matched_count = int(len(df))

    # Spatial features via the SpatialProvider. The bundle assembler in
    # connectivity.py applies the same logic; here we mirror it onto the
    # plot frame. Median dist (plain Euclidean, no frame required) is
    # computed directly; everything else flows through the provider.
    if served:
        from .neuron import _compute_median_dist_to_target_soma, _partner_soma_positions
        from .spatial import build_spatial_provider, compute_spatial_features_cached

        if spatial_provider is None:
            from types import SimpleNamespace
            spatial_provider = build_spatial_provider(
                SimpleNamespace(provider="null", provider_module=None, params={})
            )
        root_soma = nq.soma_summary().get("soma_pt_position")
        source = spec.data_query.source
        want_in = source in ("partners_in", "partners_both")
        want_out = source in ("partners_out", "partners_both")

        # `median_dist_to_target_soma` — plain Euclidean, frame-independent.
        partner_soma_positions = _partner_soma_positions(spatial_provider, served)
        median_dist_in, median_dist_out = _compute_median_dist_to_target_soma(
            nq=nq,
            partner_soma_positions=partner_soma_positions,
            root_soma_position_nm=root_soma,
            need_in=want_in, need_out=want_out,
        )

        # Provider-driven features — cached helper computes BOTH directions
        # (cheap; synapse dfs are cached) so the cache entry is reusable
        # across plot panels with different `source` values. After the
        # connectivity endpoint warms it, every plot-panel request on this
        # neuron skips the ~1.2s numpy compute.
        spatial_features = compute_spatial_features_cached(
            nq=nq,
            provider=spatial_provider,
            decoration_lookup=served,
            root_soma_position_nm=root_soma,
        )

        # Spatial feature columns: one `.map` per (column, direction).
        # ~5–10 columns × up-to-2 directions × 5K partners — usually under
        # 100ms, but worth surfacing so a regression here is visible
        # rather than disappearing into `processing_ms`.
        with timer("attach_spatial_columns"):
            manifest = list(spatial_provider.feature_manifest())
            intrinsic_specs = [s for s in manifest if s.scope == "partner_intrinsic"]
            per_direction_specs = [s for s in manifest if s.scope == "partner_per_direction"]

            # Intrinsic columns: same value for both directions. One
            # DataFrame reindex over the whole intrinsic dict beats one
            # dict-of-dicts `.map` per column.
            wanted_intrinsic = {s.name for s in intrinsic_specs}
            if wanted_intrinsic and root_ids_int is not None:
                _attach_lookup_columns(
                    df,
                    root_ids_int,
                    spatial_features.intrinsic,
                    keep=wanted_intrinsic,
                    ensure=wanted_intrinsic,
                )

            # Per-direction columns. Mirror the SPA's unified-table schema: on
            # `partners_both` they appear as `<col>_in` / `<col>_out`; on a
            # single-direction source they appear as plain `<col>`.
            def _attach_per_direction(col_name: str, lookup_in: dict, lookup_out: dict) -> None:
                # `Series.map(dict)` is a hash-join in pandas, not a
                # per-element Python callback — same result as the old
                # lambda, without the interpreter round-trip per row.
                if source == "partners_both":
                    if lookup_in:
                        df[f"{col_name}_in"] = root_ids_int.map(lookup_in)
                    if lookup_out:
                        df[f"{col_name}_out"] = root_ids_int.map(lookup_out)
                else:
                    lookup = lookup_in if source == "partners_in" else lookup_out
                    if lookup:
                        df[col_name] = root_ids_int.map(lookup)

            _attach_per_direction(
                "median_dist_to_target_soma",
                median_dist_in if want_in else {},
                median_dist_out if want_out else {},
            )
            for spec_entry in per_direction_specs:
                in_lookup = spatial_features.per_direction_in.get(spec_entry.name, {}) if want_in else {}
                out_lookup = spatial_features.per_direction_out.get(spec_entry.name, {}) if want_out else {}
                _attach_per_direction(spec_entry.name, in_lookup, out_lookup)

    # Dynamic kind dispatch happens here (post-decoration-merge) so we can
    # inspect dtypes on the resolved frame:
    #   - x AND y, exactly one axis numeric → stripplot (one jittered cloud
    #     per category bucket; same axis ordering as bar so views align).
    #     Categorical-x/numeric-y is vertical; numeric-x/categorical-y is
    #     horizontal — the builder orients off whichever axis is numeric.
    #   - x AND y, both numeric → scatter
    #   - x AND y, both categorical → heatmap (2D-histogram crosstab; cell =
    #     row count, or weight-sum when weight is bound)
    #   - x only, x non-numeric or weight bound → bar (vertical)
    #   - x only, x numeric, no weight → histogram
    #   - y only, y non-numeric or weight bound → bar (horizontal)
    #   - y only, y numeric, no weight → histogram
    # The single-axis branches are symmetric: whichever axis is bound carries
    # the variable, the opposite axis carries the count. A categorical
    # variable becomes a bar (so it gets stable ordering + true-zero universe
    # buckets); a numeric one becomes a histogram. y-only just orients those
    # horizontally.
    def _is_numeric_col(col: str | None) -> bool:
        return col is not None and col in df.columns and pd.api.types.is_numeric_dtype(df[col])

    if spec.dynamic:
        has_x = spec.x is not None
        has_y = spec.y is not None
        has_weight = spec.weight is not None
        if has_x and has_y:
            x_is_numeric = _is_numeric_col(spec.x)
            y_is_numeric = _is_numeric_col(spec.y)
            # Exactly one numeric axis → stripplot: numeric values jittered
            # within each bucket of the categorical axis. Categorical-x/
            # numeric-y draws vertical, numeric-x/categorical-y horizontal
            # (the builder picks orientation off the numeric axis). Both
            # numeric → scatter; both categorical → heatmap (count / weight-sum
            # crosstab).
            if x_is_numeric != y_is_numeric:
                chosen = "stripplot"
            elif x_is_numeric:
                chosen = "scatter"
            else:
                chosen = "heatmap"
        elif has_x and not has_y:
            chosen = "bar" if (not _is_numeric_col(spec.x) or has_weight) else "histogram"
        elif has_y and not has_x:
            chosen = "bar" if (not _is_numeric_col(spec.y) or has_weight) else "histogram"
        else:
            raise ValueError(
                "dynamic plot needs at least one of `x` or `y` bound — pick a column."
            )
        spec = spec.model_copy(update={"kind": chosen})

    # Universe lookup helper. Returns the cached list of distinct values for
    # `col` when (a) the column exists on the resolved frame, (b) it's
    # categorical, and (c) provenance traces to a cell-type / decoration
    # table. Returns None for intrinsic / synthetic / numeric columns —
    # those fall through to plotly's default colorway and to observed-only
    # x-axis ordering.
    def _column_universe(col: str | None) -> list | None:
        if not col or col not in df.columns:
            return None
        if pd.api.types.is_numeric_dtype(df[col]):
            return None
        table, bare = _provenance_for(col)
        if not table:
            return None
        universe = get_unique_values(
            client_factory=client_factory,
            ds=ctx.datastack,
            mat_version=ctx.mat_version,
            table=table,
            column=bare,
        )
        return universe or None

    hue_universe = _column_universe(spec.hue)
    # The "category axis" is the one carrying discrete labels: x for a
    # vertical bar / stripplot, y for a y-only horizontal bar or a
    # numeric-x/categorical-y horizontal stripplot. Its universe drives
    # `spec.x_universe` (true-zero rendering on bar / strip) regardless of
    # which axis it physically sits on — the field name is historical. For a
    # two-axis stripplot the category axis is whichever side isn't numeric;
    # for everything else it's the single bound axis (x first, else y).
    #
    # The heatmap is the exception: *both* axes are categorical, so each gets
    # its own universe (x_universe + y_universe) and there's no single category
    # axis. Color there encodes magnitude via a colorscale, not a categorical
    # color_map, so the color_map block below is skipped.
    y_universe = None
    color_map = None
    if spec.kind == "heatmap":
        x_universe = _column_universe(spec.x)
        y_universe = _column_universe(spec.y)
    else:
        if spec.kind == "stripplot" and spec.x is not None and spec.y is not None:
            cat_axis_col = spec.y if _is_numeric_col(spec.x) else spec.x
        else:
            cat_axis_col = spec.x if spec.x is not None else spec.y
        x_universe = (
            _column_universe(cat_axis_col) if spec.kind in ("bar", "stripplot") else None
        )

        # Universe-pinned color map. Hue wins when both the category axis and
        # hue are categorical and traceable — that's the conventional plotly
        # convention (hue drives color). Without hue, bar and stripplot fall
        # back to coloring by the category bucket so cell-type colors stay
        # consistent with a hue-driven plot of the same column elsewhere.
        if hue_universe:
            color_map = resolve_categorical_color_map(
                universe=hue_universe,
                observed=df[spec.hue].dropna().unique().tolist(),
            )
        elif x_universe and not spec.hue and cat_axis_col in df.columns:
            color_map = resolve_categorical_color_map(
                universe=x_universe,
                observed=df[cat_axis_col].dropna().unique().tolist(),
            )
    spec = spec.model_copy(update={
        "color_map": color_map, "x_universe": x_universe, "y_universe": y_universe,
    })

    # Bound axes that can't render → placeholder figure, not a red 422.
    # Two cases handled symmetrically:
    #   - column missing from the frame (per-direction spatial features
    #     skip attachment when no partner has a value, decoration tables
    #     that didn't load).
    #   - column present but every partner's value is null.
    # Hue / size graceful-degrade above; only x / y are panel-fatal so
    # they get the placeholder treatment.
    placeholder_msg: str | None = None
    for ch in ("x", "y"):
        col = getattr(spec, ch)
        if not col:
            continue
        if col not in df.columns:
            placeholder_msg = (
                f"No data — '{_format_label(col)}' isn't available for this neuron."
            )
            break
        if len(df) > 0 and df[col].isna().all():
            placeholder_msg = (
                f"No data — every partner has a null '{_format_label(col)}' here."
            )
            break
    if placeholder_msg is not None:
        fig = _empty_figure_with_message(placeholder_msg)
        _apply_layout(fig, spec.layout)
        return {
            "figure": json.loads(fig.to_json()),
            "meta": {
                "matched_count": matched_count,
                "pre_filter_count": pre_filter_count,
                "filtered": bool(cell_filters),
                "placeholder": True,
            },
        }
    # Hue / size gracefully degrade when missing: drop the binding so the
    # chart still renders (no color split / fixed marker size) instead of
    # 422-ing the request. Common case: a preset binds `hue=cell_type`
    # but no cell-type table is loaded for this datastack — the SPA-side
    # presets.ts comment at STATIC_PLOT_PRESETS already documents this
    # as the intended degrade behavior; this enforces it server-side too.
    for ch in ("hue", "size"):
        col = getattr(spec, ch)
        if col and col not in df.columns:
            spec = spec.model_copy(update={ch: None})
    # Histogram needs *something* to bin; scatter / stripplot / heatmap need
    # both axes; bar needs at least x.
    if spec.kind == "histogram" and not (spec.x or spec.y):
        raise ValueError("histogram needs `x` or `y` bound.")
    if spec.kind == "scatter" and (spec.x is None or spec.y is None):
        raise ValueError("scatter plot requires both `x` and `y` bound.")
    if spec.kind == "stripplot" and (spec.x is None or spec.y is None):
        raise ValueError("stripplot requires both `x` and `y` bound.")
    if spec.kind == "heatmap" and (spec.x is None or spec.y is None):
        raise ValueError("heatmap requires both `x` and `y` bound.")
    if spec.kind == "bar" and not (spec.x or spec.y):
        raise ValueError("bar plot requires `x` or `y` bound.")

    builder = _BUILDERS.get(spec.kind)
    if builder is None:
        raise ValueError(f"Unknown plot kind: {spec.kind!r}")
    with timer(f"plot_builder[{spec.kind}]"):
        fig = builder(df, spec)
    # Layout / depth-guide / cell-marker pass. Each step is small, but a
    # bare `to_json` on a stripplot with thousands of points has been
    # observed in the 100–300ms range, and the depth-guide annotations
    # alone scale with layer count. Wrapping the whole post-build phase
    # surfaces it as `plot_finalize` so the residual in `processing_ms`
    # actually corresponds to framework + I/O overhead.
    with timer("plot_finalize"):
        _apply_layout(fig, spec.layout)
        _apply_auto_titles(fig, spec)
        _maybe_flip_depth(fig, spec)
        _apply_equal_axes_if_spatial(fig, spec)
        # Depth-axis decorations live in `provider.meta()` for cortex; null
        # provider returns an empty meta and the guides become no-ops.
        provider_meta = spatial_provider.meta() if spatial_provider is not None else {}
        _apply_depth_guides(
            fig, spec,
            provider_meta.get("depth_range"),
            provider_meta.get("layer_boundaries"),
            provider_meta.get("layer_names"),
        )
        # The cell-depth marker is anchored to the queried neuron's soma —
        # only meaningful when there *is* a focal neuron (NeuronQuery
        # path). The embedding_cells path has no focal cell, so skip.
        if show_cell_depth and spatial_provider is not None and nq is not None:
            target_pos = _target_oriented_position(nq, spatial_provider)
            _apply_cell_position_marker(fig, spec, target_pos)
    # Plotly's to_json returns a JSON string; parse it back so Flask jsonify
    # nests it as a real object rather than a quoted string. Timed because
    # plotly's serializer is the long pole on heavy figures (per-point
    # marker arrays, customdata, hovertemplate compilation).
    with timer("plot_to_json"):
        figure_json = json.loads(fig.to_json())
    return {
        "figure": figure_json,
        "meta": {
            "matched_count": matched_count,
            "pre_filter_count": pre_filter_count,
            "filtered": bool(cell_filters),
        },
    }
