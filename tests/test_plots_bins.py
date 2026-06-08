"""Integer-aligned histogram bins (#7).

A histogram over an integer-valued column (num_soma, small counts) used to
inherit plotly's adaptive binning, which straddles bin edges across integer
boundaries — a num_soma ∈ {0,1,2,3} could render with bars sitting *between*
the integers. `_build_histogram` now forces unit-width, integer-centered bins
for whole-number columns whose span fits `_INTEGER_BIN_MAX_SPAN`, while leaving
wide-range and non-integer columns on plotly's auto-binning.

These tests lock the helper's decision boundary and that `_build_histogram`
wires it onto the correct axis (xbins vs ybins) with the user-`bins` override
still winning.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.plots import (
    DataQuery,
    PlotSpec,
    _build_histogram,
    _integer_bins,
    _INTEGER_BIN_MAX_SPAN,
)


def _hist_spec(**kw) -> PlotSpec:
    return PlotSpec(
        name="h",
        kind="histogram",
        data_query=DataQuery(source="partners_out"),
        **kw,
    )


# ----- _integer_bins decision boundary ---------------------------------------

def test_integer_bins_centers_each_integer():
    # 0..3 → one unit-wide bin per integer, edges offset by 0.5 so each bar
    # sits over its value rather than straddling the gap.
    bins = _integer_bins(pd.Series([0, 1, 2, 3, 1, 2]))
    assert bins == {"start": -0.5, "end": 3.5, "size": 1}


def test_integer_bins_accepts_whole_valued_floats():
    # Floats that happen to be whole numbers (2.0) count as integer-valued —
    # nullable/float dtypes are common after a pandas join.
    bins = _integer_bins(pd.Series([0.0, 1.0, 2.0]))
    assert bins == {"start": -0.5, "end": 2.5, "size": 1}


def test_integer_bins_rejects_fractional():
    assert _integer_bins(pd.Series([0.0, 1.5, 2.0])) is None


def test_integer_bins_rejects_wide_span():
    # Span just past the cap falls back to auto-binning (would otherwise be
    # hundreds of one-wide bins).
    span = _INTEGER_BIN_MAX_SPAN + 1
    assert _integer_bins(pd.Series([0, span])) is None


def test_integer_bins_accepts_span_at_cap():
    bins = _integer_bins(pd.Series([0, _INTEGER_BIN_MAX_SPAN]))
    assert bins is not None
    assert bins["size"] == 1


def test_integer_bins_ignores_nulls():
    # Nulls are dropped before the whole-number / span checks.
    bins = _integer_bins(pd.Series([0, 1, None, 2]))
    assert bins == {"start": -0.5, "end": 2.5, "size": 1}


def test_integer_bins_empty_is_none():
    assert _integer_bins(pd.Series([], dtype=float)) is None
    assert _integer_bins(pd.Series([None, None], dtype="object")) is None


# ----- _build_histogram wiring -----------------------------------------------

def test_build_histogram_applies_integer_xbins():
    df = pd.DataFrame({"num_soma": [0, 1, 1, 2, 3]})
    fig = _build_histogram(df, _hist_spec(x="num_soma"))
    trace = fig.data[0]
    assert trace.xbins.size == 1
    assert trace.xbins.start == -0.5


def test_build_histogram_applies_integer_ybins_on_y_axis():
    # y-only numeric histogram (the horizontal histogram) bins on y.
    df = pd.DataFrame({"num_soma": [0, 1, 2, 2, 3]})
    fig = _build_histogram(df, _hist_spec(y="num_soma"))
    trace = fig.data[0]
    assert trace.ybins.size == 1
    assert trace.ybins.start == -0.5
    assert trace.xbins.size is None


def test_explicit_bins_override_wins_over_integer_bins():
    # A user-set `bins` count takes precedence; no integer xbins applied.
    df = pd.DataFrame({"num_soma": [0, 1, 2, 3]})
    fig = _build_histogram(df, _hist_spec(x="num_soma", bins=2))
    trace = fig.data[0]
    assert trace.nbinsx == 2
    assert trace.xbins.size is None


def test_fractional_column_left_to_autobin():
    df = pd.DataFrame({"net_size": [0.1, 0.5, 1.7, 2.3]})
    fig = _build_histogram(df, _hist_spec(x="net_size"))
    trace = fig.data[0]
    assert trace.xbins.size is None
    assert trace.nbinsx is None
