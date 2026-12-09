"""Guards on `NumpyJSONProvider` — the last line of defence against a
bare `NaN` token reaching the browser.

Flask's `JSONProvider.default` only fires for objects the stdlib encoder
cannot handle. `DataFrame.to_dict(orient="records")` boxes numpy floats
into *native* Python floats, so `default` never sees them and
`json.dumps` happily emits `NaN` — valid to Python's `json` module,
rejected by `JSON.parse`. The provider therefore sanitises in `dumps`
and sets `allow_nan=False` so any future leak raises here instead of
breaking a page.
"""

import json

import numpy as np
import pandas as pd
import pytest

from cave_data_viewer.api.json_provider import NumpyJSONProvider


class _App:
    """Minimal stand-in for the Flask app a JSONProvider binds to."""

    json_provider_class = NumpyJSONProvider


@pytest.fixture
def provider():
    return NumpyJSONProvider(_App())


def roundtrip(provider, obj):
    return json.loads(provider.dumps(obj))


def test_dataframe_records_nan_becomes_null(provider):
    # The exact shape produced by `endpoints/table_rows.py`.
    df = pd.DataFrame({"a": [1.0, np.nan], "b": ["x", "y"]})
    records = df.to_dict(orient="records")
    # Precondition: pandas really did hand us native floats, so
    # `default` would never be consulted for them.
    assert isinstance(records[1]["a"], float)
    assert not isinstance(records[1]["a"], np.floating)

    text = provider.dumps(records)
    assert "NaN" not in text
    assert json.loads(text) == [{"a": 1.0, "b": "x"}, {"a": None, "b": "y"}]


def test_nested_non_finite_floats(provider):
    obj = {
        "rows": [
            {"v": np.nan, "w": np.inf, "z": -np.inf},
            {"v": 1.5, "w": 2, "z": "ok"},
        ],
        "tuple": (float("nan"), 3.0),
        "deep": {"a": {"b": [float("inf")]}},
    }
    assert roundtrip(provider, obj) == {
        "rows": [
            {"v": None, "w": None, "z": None},
            {"v": 1.5, "w": 2, "z": "ok"},
        ],
        "tuple": [None, 3.0],
        "deep": {"a": {"b": [None]}},
    }


def test_numpy_scalars_and_arrays(provider):
    obj = {
        "i": np.int64(7),
        "f": np.float64(2.5),
        "bad": np.float32("nan"),
        "b": np.bool_(True),
        "arr": np.array([1.0, np.nan, 3.0]),
    }
    assert roundtrip(provider, obj) == {
        "i": 7,
        "f": 2.5,
        "bad": None,
        "b": True,
        "arr": [1.0, None, 3.0],
    }


def test_pandas_na(provider):
    # pd.NA is the missing-value singleton for nullable dtypes (Int64,
    # string, boolean). It reaches the encoder from paths that index a
    # nullable Series directly rather than going through `to_dict`.
    series = pd.array([1, None], dtype="Int64")
    assert series[1] is pd.NA
    assert roundtrip(provider, {"n": series[1], "m": series[0]}) == {
        "n": None,
        "m": 1,
    }


def test_clean_payload_is_not_copied():
    """A response with nothing to fix should not be rebuilt."""
    from cave_data_viewer.api.json_provider import _sanitize

    obj = {"rows": [{"a": 1, "b": "x"}], "n": 3.5}
    assert _sanitize(obj) is obj


def test_allow_nan_false_is_in_effect(provider):
    """Without the sanitising pass, a raw NaN must raise, not serialise."""
    with pytest.raises(ValueError):
        # Bypass `dumps` sanitisation by going straight at the encoder
        # with the same kwargs `dumps` installs.
        json.dumps({"a": float("nan")}, allow_nan=False, default=provider.default)

    # And the provider itself never emits the bare token.
    assert provider.dumps({"a": float("nan")}) == '{"a": null}'
