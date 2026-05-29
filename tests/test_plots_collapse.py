"""High-cardinality categorical degradation: top-N + `(other)`.

A non-numeric hue with more distinct values than the render budget used to
raise (→ 422 red banner). It now folds the long tail into a single `(other)`
bucket and keeps rendering. These tests lock that behavior plus the supporting
helpers: `_collapse_categorical` (ranking + the null/other split) and
`rank_ordered_color_map` (separated palette for the collapsed regime).
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.categorical import (
    NULL_COLOR,
    NULL_LABEL,
    OTHER_COLOR,
    OTHER_LABEL,
    rank_ordered_color_map,
)
from cave_data_viewer.api.services.plots import (
    DataQuery,
    PlotSpec,
    _build_scatter,
    _collapse_categorical,
)


# ----- _collapse_categorical --------------------------------------------------

def test_collapse_noop_within_budget():
    s = pd.Series(["a", "b", "a", "c"])
    mapped, kept, collapsed = _collapse_categorical(s, budget=10)
    assert collapsed is False
    assert (mapped == s).all()
    assert set(kept) == {"a", "b", "c"}


def test_collapse_keeps_top_n_by_count():
    # 'a' x5, 'b' x3, then 40 singletons. budget=2 keeps a, b; rest → (other).
    s = pd.Series(["a"] * 5 + ["b"] * 3 + [f"v{i}" for i in range(40)])
    mapped, kept, collapsed = _collapse_categorical(s, budget=2)
    assert collapsed is True
    assert kept == ["a", "b"]
    # the 40 singletons all became (other); a/b survive verbatim.
    assert (mapped == OTHER_LABEL).sum() == 40
    assert set(mapped.unique()) == {"a", "b", OTHER_LABEL}


def test_collapse_ranks_by_weight_when_supplied():
    # By row count 'small' wins (3 rows vs 1), but 'big' carries far more
    # weight — a weighted bar must keep 'big', not 'small'.
    labels = pd.Series(["small", "small", "small", "big"])
    weights = pd.Series([1, 1, 1, 1000])
    _mapped, kept, collapsed = _collapse_categorical(labels, budget=1, weights=weights)
    assert collapsed is True
    assert kept == ["big"]


def test_collapse_preserves_nulls_separately():
    # Nulls must NOT merge into (other): "missing" and "below the cut" are
    # different signals (NULL_COLOR vs OTHER_COLOR downstream).
    s = pd.Series(["a"] * 5 + [None, None] + [f"v{i}" for i in range(10)])
    mapped, _kept, collapsed = _collapse_categorical(s, budget=1)
    assert collapsed is True
    assert mapped.isna().sum() == 2  # nulls untouched
    assert (mapped == OTHER_LABEL).sum() == 10


# ----- rank_ordered_color_map -------------------------------------------------

def test_rank_ordered_map_pins_other_and_null():
    cmap = rank_ordered_color_map(["a", "b", "c"])
    assert cmap[OTHER_LABEL] == OTHER_COLOR
    assert cmap[NULL_LABEL] == NULL_COLOR
    assert cmap[None] == NULL_COLOR
    # real categories never collide with the reserved buckets.
    assert cmap["a"] not in (OTHER_COLOR, NULL_COLOR)


def test_other_color_distinct_from_null_color():
    assert OTHER_COLOR != NULL_COLOR


# ----- scatter degrade (was a 422) --------------------------------------------

def _scatter(df: pd.DataFrame, hue_universe=None) -> dict:
    spec = PlotSpec(
        name="s",
        kind="scatter",
        data_query=DataQuery(source="partners_out"),
        x="px",
        y="py",
        hue="ct",
    )
    return _build_scatter(df, spec)


def _high_card_df(n: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "px": list(range(n)),
            "py": list(range(n)),
            "ct": [f"type_{i}" for i in range(n)],
        }
    )


def test_high_cardinality_hue_does_not_raise():
    # Regression (#1): 50 distinct non-numeric hue values used to raise
    # ValueError → 422. Must now render.
    fig = _build_scatter(
        _high_card_df(50),
        PlotSpec(
            name="s", kind="scatter", data_query=DataQuery(source="partners_out"),
            x="px", y="py", hue="ct",
        ),
    )
    assert len(fig.data) > 0


def test_high_cardinality_hue_collapses_to_budget_plus_other():
    # 50 singletons, budget 30 → 30 kept traces + 1 (other) trace = 31.
    fig = _build_scatter(
        _high_card_df(50),
        PlotSpec(
            name="s", kind="scatter", data_query=DataQuery(source="partners_out"),
            x="px", y="py", hue="ct",
        ),
    )
    names = [t.name for t in fig.data]
    assert OTHER_LABEL in names
    assert len(fig.data) == 31


def test_low_cardinality_hue_not_collapsed():
    # Within budget → every category is its own trace, no (other).
    df = pd.DataFrame({"px": range(6), "py": range(6), "ct": ["a", "b", "c"] * 2})
    fig = _build_scatter(
        df,
        PlotSpec(
            name="s", kind="scatter", data_query=DataQuery(source="partners_out"),
            x="px", y="py", hue="ct",
        ),
    )
    names = {t.name for t in fig.data}
    assert names == {"a", "b", "c"}
    assert OTHER_LABEL not in names


def test_numeric_hue_above_budget_is_single_continuous_trace():
    # Numeric hue is never collapsed; >30 distinct → one Viridis trace.
    df = pd.DataFrame({"px": range(50), "py": range(50), "ct": [float(i) for i in range(50)]})
    fig = _build_scatter(
        df,
        PlotSpec(
            name="s", kind="scatter", data_query=DataQuery(source="partners_out"),
            x="px", y="py", hue="ct",
        ),
    )
    assert len(fig.data) == 1
    assert fig.data[0].marker.colorscale is not None
