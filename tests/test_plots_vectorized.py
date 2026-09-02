"""Vectorized replacements for two per-row loops in `plots.py`.

Both are pinned against the implementations they replaced, because both
feed dtype-sensitive downstream code: `direction` becomes a categorical
hue, and the attached decoration columns drive plot-kind auto-selection
(numeric dtype -> histogram, otherwise bar).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from cave_data_viewer.api.services.plots import (
    _DIRECTION_IN_ONLY,
    _DIRECTION_OUT_ONLY,
    _DIRECTION_RECIP,
    _attach_lookup_columns,
    _direction_classes,
)


def _reference_direction_class(row) -> str:
    """The pre-vectorization `df.apply(..., axis=1)` body, verbatim."""
    has_in = (row.get("n_syn_in") or 0) > 0
    has_out = (row.get("n_syn_out") or 0) > 0
    if has_in and has_out:
        return _DIRECTION_RECIP
    if has_in:
        return _DIRECTION_IN_ONLY
    return _DIRECTION_OUT_ONLY


def test_direction_classes_match_the_row_wise_version():
    df = pd.DataFrame(
        {
            "n_syn_in": [0, 5, 3, 0, np.nan, 1],
            "n_syn_out": [7, 0, 2, 0, 4, np.nan],
        }
    )
    expected = df.apply(_reference_direction_class, axis=1).tolist()
    assert _direction_classes(df).tolist() == expected
    assert expected == [
        _DIRECTION_OUT_ONLY,
        _DIRECTION_IN_ONLY,
        _DIRECTION_RECIP,
        _DIRECTION_OUT_ONLY,
        _DIRECTION_OUT_ONLY,  # NaN in -> not "has in"
        _DIRECTION_IN_ONLY,   # NaN out -> not "has out"
    ]


def test_direction_classes_handle_nullable_int_columns():
    """`_build_unified_frame` can emit pandas nullable Int64 with pd.NA
    on the direction a partner doesn't participate in."""
    df = pd.DataFrame(
        {
            "n_syn_in": pd.array([1, pd.NA, 2], dtype="Int64"),
            "n_syn_out": pd.array([pd.NA, 3, 4], dtype="Int64"),
        }
    )
    assert _direction_classes(df).tolist() == [
        _DIRECTION_IN_ONLY,
        _DIRECTION_OUT_ONLY,
        _DIRECTION_RECIP,
    ]


def test_direction_classes_tolerate_a_missing_column():
    df = pd.DataFrame({"n_syn_out": [1, 0]})
    assert _direction_classes(df).tolist() == [
        _DIRECTION_OUT_ONLY,
        _DIRECTION_OUT_ONLY,
    ]


def test_direction_classes_return_plain_strings():
    """Object dtype of real `str`, matching what `apply` produced — the
    categorical-axis code compares these against YAML-declared values."""
    df = pd.DataFrame({"n_syn_in": [1], "n_syn_out": [1]})
    out = _direction_classes(df)
    assert out.dtype == object
    assert type(out[0]) is str


# ----- _attach_lookup_columns ------------------------------------------------


def _reference_attach(df, lookup, drop):
    """The pre-optimization `.map(lambda ...)` per column, verbatim."""
    df = df.copy()
    all_keys: set[str] = set()
    for rec in lookup.values():
        all_keys.update(rec.keys())
    for k in drop:
        all_keys.discard(k)
    for k in all_keys:
        df[k] = df["root_id"].astype(int).map(
            lambda rid, _k=k: lookup.get(rid, {}).get(_k)
        )
    return df


def test_attach_lookup_columns_matches_the_map_version():
    df = pd.DataFrame({"root_id": [1, 2, 3, 4]})
    lookup = {
        1: {"num_soma": 1, "cell_type": "pyr", "pt_position": [0, 0, 0]},
        2: {"num_soma": 2, "cell_type": "vip", "pt_position": [1, 1, 1]},
        3: {"num_soma": 1},  # sparse: no cell_type
        # 4 absent entirely
    }
    expected = _reference_attach(df, lookup, drop={"pt_position"})

    got = df.copy()
    _attach_lookup_columns(
        got, got["root_id"].astype("int64"), lookup, drop={"pt_position"}
    )

    assert set(got.columns) == set(expected.columns)
    assert "pt_position" not in got.columns
    for col in expected.columns:
        assert got[col].dtype == expected[col].dtype, col
        pd.testing.assert_series_equal(
            got[col], expected[col], check_names=False, obj=col
        )


def test_attach_lookup_columns_keeps_dense_ints_integral():
    """Every row present -> int64, exactly as `.map` inferred. A pivot
    through `DataFrame.from_dict` would give float64 here, which flips
    the histogram binner's integer-bin path."""
    df = pd.DataFrame({"root_id": [1, 2]})
    _attach_lookup_columns(
        df, df["root_id"].astype("int64"), {1: {"n": 1}, 2: {"n": 2}}
    )
    assert df["n"].dtype == "int64"


def test_attach_lookup_columns_keep_and_ensure():
    df = pd.DataFrame({"root_id": [1, 2]})
    _attach_lookup_columns(
        df,
        df["root_id"].astype("int64"),
        {1: {"depth": 1.5, "other": "x"}},
        keep={"depth", "absent_feature"},
        ensure={"depth", "absent_feature"},
    )
    # `keep` filtered `other` out; `ensure` created the column no row
    # supplied, matching the old "one column per manifest spec" behavior.
    assert "other" not in df.columns
    assert df["depth"].tolist() == [1.5, None] or np.isnan(df["depth"].iloc[1])
    assert df["absent_feature"].tolist() == [None, None]


def test_attach_lookup_columns_with_empty_lookup_still_ensures():
    df = pd.DataFrame({"root_id": [1, 2]})
    _attach_lookup_columns(
        df, df["root_id"].astype("int64"), {}, ensure={"depth"}
    )
    assert df["depth"].tolist() == [None, None]
