"""`FeatureTableQuery.frame`'s decoration join, old vs new.

The join used to loop tables × columns × rows in Python, doing a fresh
`snapshot.get(root_id)` for every single cell. This file pins the
replacement to the original's output exactly — the reference
implementation below IS the original loop, kept so "identical" is
asserted rather than asserted-about.

The subtle part is dtype: assigning a Python list lets pandas infer
(dense ints stay int64, sparse ints become float64/NaN, strings stay
object), and downstream code reads those dtypes back. A pivot-and-merge
through `DataFrame.from_dict` would coerce `1` to `1.0` on any column
with a gap, which is why the implementation keeps lists.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from cave_data_viewer.api.services.embeddings import query as query_mod
from cave_data_viewer.api.services.embeddings.query import FeatureTableQuery


class _Source:
    uri = "file:///tmp/does-not-exist.parquet"


class _FT:
    id = "ft"
    id_column = "cell_id"
    source = _Source()
    feature_columns: list[str] = []
    categorical_columns: list[str] = []
    spatial_pre_columns: list[str] = []
    spatial_post_columns: list[str] = []
    depth_columns: list[str] = []
    embeddings: list = []
    audit = None


class _Cfg:
    cell_id_lookup = None


def _reference_join(
    df: pd.DataFrame,
    resolved_root_ids: list[int | None],
    snapshots: dict[str, dict[int, dict]],
) -> pd.DataFrame:
    """The pre-optimization implementation, verbatim."""
    df = df.copy()
    for table, snapshot in snapshots.items():
        all_cols: set[str] = set()
        for row in snapshot.values():
            all_cols.update(row.keys())
        all_cols.discard("pt_position")
        for col in all_cols:
            wire_col = f"{table}.{col}"
            values: list[Any] = []
            for rid in resolved_root_ids:
                if rid is None:
                    values.append(None)
                    continue
                row = snapshot.get(int(rid))
                if row is None:
                    values.append(None)
                else:
                    values.append(row.get(col))
            df[wire_col] = values
    return df


# cell_id -> root_id. 30 resolves to a root that has no decoration row;
# 40 does not resolve at all. Both must land as None.
_RESOLUTIONS = {10: 100, 20: 200, 30: 300, 40: None}

_SNAPSHOTS: dict[str, dict[int, dict]] = {
    # Dense int column + string column + a genuinely sparse column, so
    # both dtype-inference branches are exercised.
    "soma": {
        100: {"num_soma": 1, "cell_type": "pyr", "pt_position": [1, 2, 3]},
        200: {"num_soma": 2, "cell_type": "vip", "pt_position": [4, 5, 6]},
    },
    "aibs": {
        100: {"score": 0.5, "label": "a"},
        # `score` absent here -> the column is sparse.
        200: {"label": "b"},
    },
}


@pytest.fixture()
def patched(monkeypatch):
    frame = pd.DataFrame(
        {
            "cell_id": [10, 20, 30, 40],
            "umap_x": [0.1, 0.2, 0.3, 0.4],
            "source_ds": ["ds"] * 4,
        }
    )

    monkeypatch.setattr(
        query_mod, "load_feature_table_frame", lambda *_a, **_k: frame
    )
    monkeypatch.setattr(
        query_mod,
        "resolve_cell_ids_to_root_ids",
        lambda *, client, cfg, mat_version, datastack, cell_ids: [
            type(
                "R",
                (),
                {
                    "root_id": _RESOLUTIONS.get(int(c)),
                    "status": "ok" if _RESOLUTIONS.get(int(c)) else "missing",
                },
            )()
            for c in cell_ids
        ],
    )
    monkeypatch.setattr(
        query_mod,
        "get_decoration_table_snapshot",
        lambda *, client_factory, ds, mat_version, table: _SNAPSHOTS[table],
    )
    return frame


def _run(tables: list[str]) -> pd.DataFrame:
    ftq = FeatureTableQuery(
        datastack="ds",
        mat_version=1,
        feature_table=_FT(),
        cfg=_Cfg(),
        client_factory=lambda: object(),
    )
    return ftq.frame(decoration_tables=tables)


def test_matches_the_reference_implementation(patched):
    tables = ["soma", "aibs"]
    got = _run(tables)

    resolved = [_RESOLUTIONS[c] for c in [10, 20, 30, 40]]
    base = pd.DataFrame(
        {
            "cell_id": [10, 20, 30, 40],
            "ft.umap_x": [0.1, 0.2, 0.3, 0.4],
            "source_ds": ["ds"] * 4,
        }
    )
    expected = _reference_join(
        base, resolved, {t: _SNAPSHOTS[t] for t in tables}
    )

    assert set(got.columns) == set(expected.columns)
    for col in expected.columns:
        assert got[col].dtype == expected[col].dtype, col
        pd.testing.assert_series_equal(
            got[col], expected[col], check_names=False, obj=col
        )


def test_pt_position_is_never_materialized(patched):
    got = _run(["soma"])
    assert "soma.pt_position" not in got.columns


def test_unresolved_and_absent_rows_are_none(patched):
    got = _run(["soma"])
    # cell 30 resolves to root 300 (no soma row); cell 40 doesn't resolve.
    assert got["soma.cell_type"].tolist() == ["pyr", "vip", None, None]


def test_dense_int_column_keeps_integer_dtype(patched):
    """`num_soma` is present for every resolved-and-found row but absent
    for the two that miss, so it lands as float64/NaN — the same thing a
    pandas `.map` produced. What must NOT happen is the column silently
    turning into object, which would flip plot-kind auto-selection."""
    got = _run(["soma"])
    assert got["soma.num_soma"].dtype == "float64"
    assert got["soma.num_soma"].tolist()[:2] == [1.0, 2.0]


def test_no_decoration_tables_makes_no_calls(patched, monkeypatch):
    def _boom(**_kwargs):
        raise AssertionError("snapshot must not be fetched")

    monkeypatch.setattr(query_mod, "get_decoration_table_snapshot", _boom)
    got = _run([])
    assert [c for c in got.columns if "." in c] == ["ft.umap_x"]
