"""Median + IQR overlay on the stripplot.

A bare stripplot shows every point but makes central tendency hard to read in
a dense bucket. `_build_stripplot` now lays a thin precomputed box over the
dots: a Q1–Q3 rectangle with a median tick and the whisker fences pinned to
the quartiles, so no whiskers draw (the jittered dots already carry spread +
tails). These tests lock the overlay's statistics, the no-whisker invariant,
and that it orients / groups alongside the points it summarizes.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.plots import (
    DataQuery,
    PlotSpec,
    _build_stripplot,
)


def _strip_spec(**kw) -> PlotSpec:
    return PlotSpec(
        name="s",
        kind="stripplot",
        data_query=DataQuery(source="partners_out"),
        **kw,
    )


def _summary_traces(fig) -> list:
    # Points traces use boxpoints="all"; the overlay uses boxpoints=False.
    return [t for t in fig.data if t.type == "box" and t.boxpoints is False]


def _points_traces(fig) -> list:
    return [t for t in fig.data if t.type == "box" and t.boxpoints == "all"]


# Two clean buckets: quartiles land on integers under linear interpolation.
#   a: [0,1,2,3,4] → q1=1, median=2, q3=3
#   b: [10..14]    → q1=11, median=12, q3=13
_DF = pd.DataFrame(
    {
        "cell_type": ["a"] * 5 + ["b"] * 5,
        "val": [0, 1, 2, 3, 4, 10, 11, 12, 13, 14],
    }
)


def test_overlay_quartiles_match_each_bucket():
    fig = _build_stripplot(_DF, _strip_spec(x="cell_type", y="val"))
    summaries = _summary_traces(fig)
    assert len(summaries) == 1
    s = summaries[0]
    assert list(s.x) == ["a", "b"]
    assert list(s.q1) == [1, 11]
    assert list(s.median) == [2, 12]
    assert list(s.q3) == [3, 13]


def test_overlay_has_no_whiskers():
    # Fences pinned to the quartiles → zero-length whiskers; caps off too.
    s = _summary_traces(_build_stripplot(_DF, _strip_spec(x="cell_type", y="val")))[0]
    assert list(s.lowerfence) == list(s.q1)
    assert list(s.upperfence) == list(s.q3)
    assert s.whiskerwidth == 0


def test_overlay_is_unfilled_and_drawn_on_top():
    fig = _build_stripplot(_DF, _strip_spec(x="cell_type", y="val"))
    s = _summary_traces(fig)[0]
    assert s.fillcolor == "rgba(0,0,0,0)"  # outline only, dots stay visible
    assert s.boxpoints is False             # the overlay contributes no points
    # Added after the point traces so it renders above the dots.
    assert list(fig.data).index(s) > list(fig.data).index(_points_traces(fig)[-1])


def test_overlay_orients_horizontally_with_the_strip():
    # numeric-x / categorical-y → horizontal strip; overlay follows.
    fig = _build_stripplot(_DF, _strip_spec(x="val", y="cell_type"))
    s = _summary_traces(fig)[0]
    assert s.orientation == "h"
    assert list(s.y) == ["a", "b"]


def test_overlay_per_hue_shares_the_point_slot():
    df = pd.DataFrame(
        {
            "cell_type": ["a", "a", "a", "a"],
            "val": [0, 2, 10, 12],
            "direction": ["in", "in", "out", "out"],
        }
    )
    fig = _build_stripplot(df, _strip_spec(x="cell_type", y="val", hue="direction"))
    summaries = _summary_traces(fig)
    points = _points_traces(fig)
    # One overlay per hue value, each pinned to its hue's offset slot so it
    # sits over the right sub-strip.
    assert {s.offsetgroup for s in summaries} == {"in", "out"}
    assert {p.offsetgroup for p in points} == {"in", "out"}
    assert all(s.alignmentgroup == "strip" for s in summaries)


def test_single_point_bucket_degenerates_to_a_median_tick():
    # A lone value → q1 == median == q3 (a flat tick), no error.
    df = pd.DataFrame({"cell_type": ["solo"], "val": [7.0]})
    s = _summary_traces(_build_stripplot(df, _strip_spec(x="cell_type", y="val")))[0]
    assert list(s.q1) == list(s.median) == list(s.q3) == [7.0]
