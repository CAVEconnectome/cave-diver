"""Dynamic plot kind dispatch + single-axis orientation.

`resolve_plot` picks the chart kind from which axes the caller binds and the
dtype of the bound column(s). These tests lock the dispatch table — especially
the y-only branches, which historically hardcoded `histogram` and silently
downgraded a categorical y (losing stable ordering + true-zero buckets).

The builders are pure `(df, spec)` functions and `resolve_plot`'s no-decoration
path never touches CAVE for bare column names, so a tiny fake NeuronQuery that
just returns a dataframe is enough — no Flask app, no network, no fake client.
"""

from __future__ import annotations

import pandas as pd
import pytest

from cave_data_viewer.api.services.plots import DataQuery, PlotSpec, resolve_plot


class FakeNeuronQuery:
    """Minimal NeuronQuery stand-in for the partners_out path.

    `resolve_plot` only reaches for `partners_out()` (source=partners_out),
    `datastack`, `mat_version`, and `soma_table` on the no-decoration path.
    `soma_table=None` + no decoration_tables means `needs_decoration` is False,
    so the whole CAVE-touching branch is skipped.
    """

    def __init__(self, df: pd.DataFrame):
        self._df = df
        self.datastack = "ds"
        self.mat_version = 1
        self.soma_table = None

    def partners_out(self) -> pd.DataFrame:
        return self._df


def _resolve(df: pd.DataFrame, bindings: dict) -> dict:
    spec = PlotSpec(
        name="dyn",
        kind="scatter",  # overridden by dynamic dispatch
        data_query=DataQuery(source="partners_out"),
        dynamic=True,
    )
    return resolve_plot(
        spec=spec,
        nq=FakeNeuronQuery(df),
        decoration_tables=None,
        column_override=None,
        bindings=bindings,
        client_factory=lambda: None,
        spatial_provider=None,
    )


@pytest.fixture()
def df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "cell_type": ["a", "b", "a", "c", None],
            "net_size": [1.0, 2.0, 3.0, 4.0, 5.0],
            "n_syn": [10, 20, 30, 40, 50],
        }
    )


def _first_trace(result: dict) -> dict:
    # The data trace is first; depth guides / cell markers append after.
    return result["figure"]["data"][0]


# ----- single-axis dispatch ---------------------------------------------------

def test_x_only_numeric_is_histogram(df):
    assert _first_trace(_resolve(df, {"x": "net_size"}))["type"] == "histogram"


def test_x_only_categorical_is_bar(df):
    trace = _first_trace(_resolve(df, {"x": "cell_type"}))
    assert trace["type"] == "bar"
    # vertical bar: categories along x, no horizontal orientation flag.
    assert trace.get("orientation") in (None, "v")


def test_y_only_numeric_is_histogram(df):
    # Regression: y-only used to be hardcoded histogram regardless of dtype —
    # numeric y is genuinely a histogram, so this stays true.
    trace = _first_trace(_resolve(df, {"y": "net_size"}))
    assert trace["type"] == "histogram"


def test_y_only_categorical_is_horizontal_bar(df):
    # Regression (#3): a categorical y used to become a categorical *histogram*,
    # losing stable ordering + true-zero buckets. It should now be a bar, drawn
    # horizontally so "bound to y" means "variable on y".
    trace = _first_trace(_resolve(df, {"y": "cell_type"}))
    assert trace["type"] == "bar"
    assert trace["orientation"] == "h"


def test_x_only_numeric_with_weight_is_bar(df):
    # Weight forces an aggregation → bar even on a numeric axis.
    trace = _first_trace(_resolve(df, {"x": "net_size", "weight": "n_syn"}))
    assert trace["type"] == "bar"


def test_y_only_numeric_with_weight_is_bar(df):
    trace = _first_trace(_resolve(df, {"y": "net_size", "weight": "n_syn"}))
    assert trace["type"] == "bar"
    assert trace["orientation"] == "h"


# ----- two-axis dispatch ------------------------------------------------------

def test_both_numeric_is_scatter(df):
    assert _first_trace(_resolve(df, {"x": "net_size", "y": "n_syn"}))["type"] == "scatter"


def test_categorical_x_numeric_y_is_stripplot(df):
    # stripplot is built on go.Box with a transparent box.
    trace = _first_trace(_resolve(df, {"x": "cell_type", "y": "net_size"}))
    assert trace["type"] == "box"
    # vertical strip: categories along x, no horizontal orientation flag.
    assert trace.get("orientation") in (None, "v")


def test_numeric_x_categorical_y_is_horizontal_stripplot(df):
    # #4: exactly-one-numeric-axis is the stripplot signature in *either*
    # order. numeric-x/categorical-y draws horizontally (categories on y).
    trace = _first_trace(_resolve(df, {"x": "net_size", "y": "cell_type"}))
    assert trace["type"] == "box"
    assert trace["orientation"] == "h"


def test_both_categorical_is_heatmap(df):
    # #5: two categorical axes → heatmap (2D-histogram crosstab), not
    # stripplot (which needs a numeric magnitude axis to spread points along).
    trace = _first_trace(_resolve(df, {"x": "cell_type", "y": "cell_type"}))
    assert trace["type"] == "heatmap"


# ----- count-axis labeling ----------------------------------------------------

def _axis_title(result: dict, axis: str) -> str | None:
    ax = result["figure"]["layout"].get(axis, {})
    title = ax.get("title")
    if isinstance(title, dict):
        return title.get("text")
    return title


def test_x_only_histogram_labels_y_count(df):
    assert _axis_title(_resolve(df, {"x": "net_size"}), "yaxis") == "count"


def test_y_only_histogram_labels_x_count(df):
    # Regression (#2): the magnitude axis on a y-only histogram is x, which
    # used to be left unlabeled.
    assert _axis_title(_resolve(df, {"y": "net_size"}), "xaxis") == "count"


def test_y_only_weighted_bar_labels_x_with_weight(df):
    # Magnitude axis named after the summed weight column.
    assert _axis_title(_resolve(df, {"y": "cell_type", "weight": "n_syn"}), "xaxis") == "n_syn"


# ----- no-axis error ----------------------------------------------------------

def test_no_axis_raises(df):
    with pytest.raises(ValueError):
        _resolve(df, {})
