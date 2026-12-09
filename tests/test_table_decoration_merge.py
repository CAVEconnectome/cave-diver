"""Merging decoration snapshots onto a base table's rows.

Pandas-level, no Flask and no CAVE. The cases here are the ones the
connectivity path never exercises, because a partner frame has exactly one
row per root_id while an arbitrary CAVE table does not:

- a synapse table has *many* rows sharing one root_id,
- a table can carry `pt_root_id = 0` (CAVE's "no root" sentinel),
- and a merged column can be sparse, which is where pandas' dtype
  inference quietly turns a dense integer column into floats.
"""

from __future__ import annotations

import pandas as pd
import pytest

from cave_data_viewer.api.services.decoration import TableSnapshot
from cave_data_viewer.api.services.table_decoration import (
    decoration_column_groups,
    extract_join_ids,
    join_column_dtype_warning,
    merge_decoration_columns,
)


def snap(table, rows, *, status="fresh"):
    cols: dict[str, None] = {}
    for record in rows.values():
        for key in record:
            if key != "pt_position":
                cols.setdefault(key, None)
    return TableSnapshot(
        table=table, rows=rows, columns=tuple(cols),
        status=status, fetched_at=1.0,
    )


def _counts(stats: dict) -> dict:
    """Just the match counts — the ambiguity keys are asserted separately."""
    return {k: stats[k] for k in ("rows_matched", "rows_unmatched")}


def merge(df, snapshots, join_column="pt_root_id"):
    ids = extract_join_ids(df, join_column)
    return merge_decoration_columns(df, snapshots, ids, order=list(snapshots))


class TestExtractJoinIds:
    def test_maps_values_positionally(self):
        df = pd.DataFrame({"pt_root_id": [10, 20, 30]})
        assert extract_join_ids(df, "pt_root_id") == [10, 20, 30]

    def test_zero_is_the_no_root_sentinel(self):
        # Joining on 0 would false-match every unrooted annotation together.
        df = pd.DataFrame({"pt_root_id": [10, 0, 30]})
        assert extract_join_ids(df, "pt_root_id") == [10, None, 30]

    def test_nulls_become_none(self):
        df = pd.DataFrame({"pt_root_id": pd.array([10, None, 30], dtype="Int64")})
        assert extract_join_ids(df, "pt_root_id") == [10, None, 30]

    def test_string_ids_are_coerced(self):
        df = pd.DataFrame({"pt_root_id": ["864691135771736907", "0", ""]})
        assert extract_join_ids(df, "pt_root_id") == [864691135771736907, None, None]

    def test_missing_column_raises(self):
        with pytest.raises(KeyError):
            extract_join_ids(pd.DataFrame({"a": [1]}), "pt_root_id")


class TestMerge:
    def test_namespaces_columns_and_carries_values(self):
        df = pd.DataFrame({"id": [1, 2], "pt_root_id": [10, 20]})
        out, stats = merge(df, {"prf": snap("prf", {10: {"status": "clean"}})})
        assert "prf.status" in out.columns
        assert out["prf.status"].tolist() == ["clean", None]
        assert _counts(stats["prf"]) == {"rows_matched": 1, "rows_unmatched": 1}

    def test_every_row_sharing_a_root_gets_the_value(self):
        # The synapse-table case. Index assignment would fill only row 0.
        df = pd.DataFrame({"id": [1, 2, 3], "pre_pt_root_id": [10, 10, 20]})
        out, stats = merge(
            df, {"prf": snap("prf", {10: {"status": "clean"}})}, "pre_pt_root_id",
        )
        assert out["prf.status"].tolist() == ["clean", "clean", None]
        assert _counts(stats["prf"]) == {"rows_matched": 2, "rows_unmatched": 1}

    def test_sentinel_and_null_roots_never_match(self):
        df = pd.DataFrame({"pt_root_id": pd.array([0, None, 10], dtype="Int64")})
        out, _ = merge(
            df, {"prf": snap("prf", {0: {"status": "bogus"}, 10: {"status": "ok"}})},
        )
        assert out["prf.status"].tolist() == [None, None, "ok"]

    def test_stats_account_for_every_scanned_row(self):
        df = pd.DataFrame({"pt_root_id": [10, 20, 30, 0]})
        _, stats = merge(df, {"prf": snap("prf", {10: {"s": 1}})})
        assert stats["prf"]["rows_matched"] + stats["prf"]["rows_unmatched"] == len(df)

    def test_dense_integer_column_stays_integral(self):
        # Plain-list assignment preserves pandas' inference; building a frame
        # and reindexing would coerce to float.
        df = pd.DataFrame({"pt_root_id": [10, 20]})
        out, _ = merge(df, {"t": snap("t", {10: {"n": 1}, 20: {"n": 2}})})
        assert out["t.n"].tolist() == [1, 2]
        assert pd.api.types.is_integer_dtype(out["t.n"])

    def test_sparse_integer_column_holds_none_not_a_crash(self):
        df = pd.DataFrame({"pt_root_id": [10, 20]})
        out, _ = merge(df, {"t": snap("t", {10: {"n": 1}})})
        assert out["t.n"].tolist()[0] == 1
        assert pd.isna(out["t.n"].tolist()[1])

    def test_pt_position_is_never_merged(self):
        # Smuggled through the soma path for spatial features; not a column.
        df = pd.DataFrame({"pt_root_id": [10]})
        out, _ = merge(df, {"s": snap("s", {10: {"num_soma": 1, "pt_position": [1, 2, 3]}})})
        assert "s.num_soma" in out.columns
        assert "s.pt_position" not in out.columns

    def test_two_tables_with_the_same_column_name_coexist(self):
        df = pd.DataFrame({"pt_root_id": [10]})
        out, _ = merge(df, {
            "a": snap("a", {10: {"cell_type": "BC"}}),
            "b": snap("b", {10: {"cell_type": "MC"}}),
        })
        assert out["a.cell_type"].tolist() == ["BC"]
        assert out["b.cell_type"].tolist() == ["MC"]

    def test_unavailable_table_contributes_no_columns(self):
        # A column of nulls would be indistinguishable from real absent
        # data; omitting it lets the caller disclose the failure instead.
        df = pd.DataFrame({"pt_root_id": [10]})
        out, stats = merge(
            df, {"prf": snap("prf", {10: {"status": "clean"}}, status="unavailable")},
        )
        assert not any(c.startswith("prf.") for c in out.columns)
        assert _counts(stats["prf"]) == {"rows_matched": 0, "rows_unmatched": 1}

    def test_no_merged_root_id_column_leaks_in(self):
        # The SPA unions `*_root_id` columns for its Neuroglancer scopes; a
        # merged one would inject foreign segments into "all N".
        # `_decoration_df_to_lookup` strips these upstream, so the snapshot
        # simply never carries them — asserted here as the contract.
        df = pd.DataFrame({"pt_root_id": [10]})
        out, _ = merge(df, {"prf": snap("prf", {10: {"status": "clean"}})})
        merged = [c for c in out.columns if "." in c]
        assert not any(c.endswith("_root_id") for c in merged)

    def test_length_mismatch_is_refused(self):
        df = pd.DataFrame({"pt_root_id": [10, 20]})
        with pytest.raises(ValueError, match="does not match frame length"):
            merge_decoration_columns(df, {}, [10], order=[])

    def test_empty_frame_merges_cleanly(self):
        df = pd.DataFrame({"pt_root_id": pd.array([], dtype="Int64")})
        out, stats = merge(df, {"prf": snap("prf", {10: {"status": "clean"}})})
        assert len(out) == 0
        assert _counts(stats["prf"]) == {"rows_matched": 0, "rows_unmatched": 0}


class TestDtypeWarning:
    def test_flags_a_float_join_column(self):
        # Root ids past 2**53 are already lossy here — surface, don't fix.
        df = pd.DataFrame({"pt_root_id": [1.0, 2.0]})
        assert join_column_dtype_warning(df, "pt_root_id") is not None

    def test_silent_for_integer_columns(self):
        df = pd.DataFrame({"pt_root_id": pd.array([1, None], dtype="Int64")})
        assert join_column_dtype_warning(df, "pt_root_id") is None

    def test_silent_for_string_columns(self):
        df = pd.DataFrame({"pt_root_id": ["1", "2"]})
        assert join_column_dtype_warning(df, "pt_root_id") is None


class TestColumnGroups:
    def test_follows_requested_order_not_dict_order(self):
        snapshots = {
            "b": snap("b", {1: {"x": 1}}),
            "a": snap("a", {1: {"y": 2}}),
        }
        groups = decoration_column_groups(snapshots, order=["a", "b"])
        assert [g["name"] for g in groups] == ["a", "b"]
        assert all(g["kind"] == "table" for g in groups)

    def test_columns_are_namespaced(self):
        groups = decoration_column_groups(
            {"prf": snap("prf", {1: {"status": "x"}})}, order=["prf"],
        )
        assert groups[0]["columns"] == ["prf.status"]

    def test_unavailable_table_keeps_an_empty_group(self):
        # So the SPA can render its chip as degraded rather than have the
        # table silently vanish from the header.
        groups = decoration_column_groups(
            {"prf": snap("prf", {}, status="unavailable")}, order=["prf"],
        )
        assert groups == [{"name": "prf", "kind": "table", "columns": []}]
