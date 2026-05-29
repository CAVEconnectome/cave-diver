"""Cat × cat heatmap (#5) — a 2D-histogram crosstab.

Both axes categorical → a heatmap whose cells are row counts, or the sum of a
bound `weight` column. Both axes reuse the shared category ordering +
completeness (every universe category gets a row/column, empty pairs shown as
explicit zeros) so the grid is comparable across neurons. Color encodes
magnitude via a sequential colorscale, not a categorical color_map.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.plots import (
    DataQuery,
    PlotSpec,
    _build_heatmap,
)


def _heatmap_spec(**kw) -> PlotSpec:
    return PlotSpec(
        name="h",
        kind="heatmap",
        data_query=DataQuery(source="partners_out"),
        **kw,
    )


# x ∈ {a,b}, y ∈ {p,q}. Counts:
#   (x=a,y=p)=2  (x=b,y=p)=1  (x=a,y=q)=1  (x=b,y=q)=0
_DF = pd.DataFrame(
    {
        "ct_x": ["a", "a", "b", "a"],
        "ct_y": ["p", "p", "p", "q"],
        "n_syn": [10, 20, 100, 5],
    }
)


def _z(fig) -> dict:
    """{(x_label, y_label): z} for easy assertions independent of axis order."""
    h = fig.data[0]
    out = {}
    for i, yv in enumerate(h.y):
        for j, xv in enumerate(h.x):
            out[(xv, yv)] = h.z[i][j]
    return out


def test_heatmap_cells_are_counts():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y"))
    z = _z(fig)
    assert z[("a", "p")] == 2
    assert z[("b", "p")] == 1
    assert z[("a", "q")] == 1
    assert z[("b", "q")] == 0  # empty pair shown as an explicit zero


def test_heatmap_weight_sums_instead_of_counts():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y", weight="n_syn"))
    z = _z(fig)
    assert z[("a", "p")] == 30   # 10 + 20
    assert z[("b", "p")] == 100
    assert z[("a", "q")] == 5
    assert z[("b", "q")] == 0
    # colorbar names the summed column.
    assert fig.data[0].colorbar.title.text == "n_syn"


def test_heatmap_colorbar_defaults_to_count():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y"))
    assert fig.data[0].colorbar.title.text == "count"


def test_heatmap_completes_both_axes_to_universe():
    # Universe adds a never-observed category on each axis → it still gets a
    # row / column of zeros, matching the bar's true-zero completeness.
    fig = _build_heatmap(
        _DF,
        _heatmap_spec(
            x="ct_x", y="ct_y",
            x_universe=["a", "b", "c"],      # c unobserved
            y_universe=["p", "q", "r"],      # r unobserved
        ),
    )
    h = fig.data[0]
    assert list(h.x) == ["a", "b", "c"]
    assert list(h.y) == ["p", "q", "r"]
    z = _z(fig)
    assert z[("c", "p")] == 0 and z[("a", "r")] == 0  # zero-filled


def test_heatmap_null_buckets_sort_last_on_both_axes():
    df = pd.DataFrame({"ct_x": ["a", None], "ct_y": [None, "p"]})
    fig = _build_heatmap(df, _heatmap_spec(x="ct_x", y="ct_y"))
    assert list(fig.data[0].x)[-1] == "(none)"
    assert list(fig.data[0].y)[-1] == "(none)"


def test_heatmap_zero_anchored_colorscale():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y"))
    # zmin pinned to 0 so an empty grid cell reads as the light end, not mid-scale.
    assert fig.data[0].zmin == 0


# ----- in-cell annotations replace tooltips ----------------------------------

def _ann(fig) -> dict:
    """{(x, y): text} over the figure's layout annotations."""
    return {(a.x, a.y): a.text for a in fig.layout.annotations}


def test_heatmap_annotates_nonzero_cells_and_skips_zeros():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y"))
    ann = _ann(fig)
    assert ann[("a", "p")] == "2"
    assert ann[("b", "p")] == "1"
    assert ann[("a", "q")] == "1"
    # the empty (b, q) pair gets no label — the light cell already reads as zero.
    assert ("b", "q") not in ann
    assert "0" not in ann.values()


def test_heatmap_weight_annotations_show_the_sum():
    fig = _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y", weight="n_syn"))
    ann = _ann(fig)
    assert ann[("a", "p")] == "30"   # 10 + 20
    assert ann[("b", "p")] == "100"


def test_heatmap_suppresses_tooltips():
    # Tooltips would occlude the grid; the in-cell labels carry the values.
    assert _build_heatmap(_DF, _heatmap_spec(x="ct_x", y="ct_y")).data[0].hoverinfo == "skip"


def test_heatmap_large_values_are_abbreviated():
    df = pd.DataFrame({"ct_x": ["a", "a"], "ct_y": ["p", "p"], "w": [8000, 4500]})
    fig = _build_heatmap(df, _heatmap_spec(x="ct_x", y="ct_y", weight="w"))
    assert _ann(fig)[("a", "p")] == "12.5k"  # 12500 → 12.5k
