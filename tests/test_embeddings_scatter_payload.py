"""Scatter payload shaping: null handling and the source_ds encoding.

The null-coercion helpers replaced per-element `pd.isna` comprehensions
that ran three times over a ~100k-row frame; `source_ds` moved from one
string per row to a dictionary encoding, since in a single-datastack
universe every row carried an identical copy of the same string.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from cave_data_viewer.api.services.embeddings.scatter import (
    _dictionary_encode,
    _nullable_float_list,
    _nullable_str_list,
)


def test_nullable_float_list_matches_the_comprehension():
    series = pd.Series([1.5, np.nan, 0.0, -2.25, None])
    expected = [None if pd.isna(v) else float(v) for v in series.tolist()]
    got = _nullable_float_list(series)
    assert got == expected
    assert all(v is None or type(v) is float for v in got)


def test_nullable_float_list_coerces_integer_columns():
    series = pd.Series([1, 2, 3])
    assert _nullable_float_list(series) == [1.0, 2.0, 3.0]


def test_nullable_float_list_on_empty_series():
    assert _nullable_float_list(pd.Series([], dtype="float64")) == []


def test_nullable_str_list_matches_the_comprehension():
    series = pd.Series(["pyr", None, "vip", np.nan])
    expected = [None if pd.isna(v) else str(v) for v in series.tolist()]
    got = _nullable_str_list(series)
    assert got == expected == ["pyr", None, "vip", None]


def test_nullable_str_list_stringifies_non_strings():
    """Object-dtype categorical column carrying mixed types — the
    reference comprehension is `str(v)` over `series.tolist()`, so an
    int stays "1" (and a float64 column's 1.0 would stay "1.0")."""
    series = pd.Series([1, None, 2.5, True], dtype=object)
    expected = [None if pd.isna(v) else str(v) for v in series.tolist()]
    assert _nullable_str_list(series) == expected == ["1", None, "2.5", "True"]


def test_dictionary_encode_single_datastack():
    values, codes = _dictionary_encode(pd.Series(["minnie65_public"] * 5))
    assert values == ["minnie65_public"]
    assert codes == [0, 0, 0, 0, 0]


def test_dictionary_encode_multi_datastack_round_trips():
    raw = ["ds_a", "ds_b", "ds_a", "ds_c", "ds_b"]
    values, codes = _dictionary_encode(pd.Series(raw))
    assert [values[c] for c in codes] == raw
    assert sorted(values) == values, "categories are sorted, so codes are stable"


def test_dictionary_encode_on_empty_frame():
    values, codes = _dictionary_encode(pd.Series([], dtype=object))
    assert values == []
    assert codes == []
