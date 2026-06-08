"""Shared category-axis contract between the bar and stripplot builders.

Both put a categorical axis on x (vertical) or y (horizontal) and must agree
on order *and completeness*: every value in the cell-type universe gets a slot,
even ones this neuron has zero partners in. The bar surfaces empties via its
zero-fill reindex; the strip (no aggregation to reindex) registers them with an
invisible spacer trace. These tests lock that the two stay in lockstep and that
the strip's markers stay legible on a light background.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.plots import (
    DataQuery,
    PlotSpec,
    _build_bar,
    _build_stripplot,
)

# Universe with two cell types the frame never observes (PV, ITCperi). A null
# cell_type is present too, so the (none) bucket should appear at the end.
_UNIVERSE = ["PV", "MC", "L4IT", "ITC", "ITCperi"]
_DF = pd.DataFrame(
    {
        "cell_type": ["L4IT", "L4IT", "MC", "ITC", None, "L4IT"],
        "val": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
    }
)


def _bar(**kw):
    return _build_bar(
        _DF,
        PlotSpec(name="b", kind="bar", data_query=DataQuery(source="partners_out"),
                 x_universe=_UNIVERSE, **kw),
    )


def _strip(**kw):
    return _build_stripplot(
        _DF,
        PlotSpec(name="s", kind="stripplot", data_query=DataQuery(source="partners_out"),
                 x_universe=_UNIVERSE, **kw),
    )


def _axis_order(fig, axis):
    ax = fig.layout[axis]
    return list(ax.categoryarray) if ax.categoryarray else None


def _spacer(fig):
    # The completeness spacer is the lone go.Scatter trace; points/overlay are
    # go.Box.
    scatters = [t for t in fig.data if t.type == "scatter"]
    return scatters[0] if scatters else None


# ----- order + completeness parity -------------------------------------------

def test_bar_and_strip_share_category_order():
    assert _axis_order(_bar(x="cell_type"), "xaxis") == [
        "ITC", "ITCperi", "L4IT", "MC", "PV", "(none)"
    ]
    assert _axis_order(_strip(x="cell_type", y="val"), "xaxis") == _axis_order(
        _bar(x="cell_type"), "xaxis"
    )


def test_strip_registers_zero_data_universe_categories():
    # The bug: categoryorder='array' alone won't surface universe categories
    # with no points. The spacer must register the full set, incl. PV/ITCperi
    # which never appear in the frame.
    fig = _strip(x="cell_type", y="val")
    spacer = _spacer(fig)
    assert spacer is not None
    assert list(spacer.x) == ["ITC", "ITCperi", "L4IT", "MC", "PV", "(none)"]
    # unobserved categories really are registered:
    assert "PV" in spacer.x and "ITCperi" in spacer.x


def test_strip_spacer_is_invisible_and_in_range():
    fig = _strip(x="cell_type", y="val")
    spacer = _spacer(fig)
    assert spacer.marker.opacity == 0
    # Parked at the min observed value so it can't stretch the magnitude axis.
    assert set(spacer.y) == {1.0}
    assert spacer.hoverinfo == "skip"
    assert spacer.showlegend is False


def test_horizontal_strip_registers_on_y_axis():
    # numeric-x / categorical-y → horizontal; the spacer + order live on y.
    fig = _strip(x="val", y="cell_type")
    assert _axis_order(fig, "yaxis") == ["ITC", "ITCperi", "L4IT", "MC", "PV", "(none)"]
    spacer = _spacer(fig)
    assert list(spacer.y) == ["ITC", "ITCperi", "L4IT", "MC", "PV", "(none)"]
    assert set(spacer.x) == {1.0}  # value-axis fill


def test_no_universe_falls_back_to_observed_only():
    # Without a universe, both builders show only observed categories (still
    # alphabetical, null last) — and still agree.
    bar = _build_bar(_DF, PlotSpec(name="b", kind="bar",
                                   data_query=DataQuery(source="partners_out"), x="cell_type"))
    strip = _build_stripplot(_DF, PlotSpec(name="s", kind="stripplot",
                                           data_query=DataQuery(source="partners_out"),
                                           x="cell_type", y="val"))
    assert _axis_order(bar, "xaxis") == ["ITC", "L4IT", "MC", "(none)"]
    assert _axis_order(strip, "xaxis") == _axis_order(bar, "xaxis")


# ----- marker legibility -----------------------------------------------------

def test_strip_markers_sized_and_outlined_for_light_bg():
    fig = _strip(x="cell_type", y="val")
    point_trace = next(t for t in fig.data if t.type == "box" and t.boxpoints == "all")
    assert point_trace.marker.size == 5
    assert point_trace.marker.opacity == 0.7
    # A thin dark outline gives pale tab20-light colors a defined edge.
    assert point_trace.marker.line.width == 0.5
    assert point_trace.marker.line.color == "rgba(40,40,40,0.55)"
