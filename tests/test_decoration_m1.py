"""A decoration must be m:1 onto cells, and where it isn't, say so.

The rule this pins:

- A **base** table may carry several rows per root. That is meaningful —
  a myelin or synapse-adjacent annotation is not one-per-cell — and the
  merge fans the decoration value out across all of them.
- A **decoration** must not expand the row count. It never can, because a
  snapshot is looked up once per base row; that half is structural.
- But where the decoration source has several rows for one root, there is
  no defensible value to show. Those roots merge to blank, and a blank is
  otherwise indistinguishable from "this cell has no annotation" — which
  makes the merged column impossible to read.

So the snapshot now caches every row CAVE returned and the ambiguity is
*counted and reported* rather than silently swallowed at fetch time.
"""

from __future__ import annotations

import pandas as pd
import pytest

from cave_data_viewer.api.services.decoration import (
    _decoration_df_to_lookup,
    ambiguous_roots,
    unambiguous_rows,
)
from cave_data_viewer.api.services.table_decoration import (
    extract_join_ids,
    merge_decoration_columns,
)


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


class TestSnapshotPreservesEveryRow:
    def test_a_single_row_root_is_a_one_element_list(self):
        snap = _decoration_df_to_lookup(_df([{"pt_root_id": 10, "status": "clean"}]))
        assert snap == {10: [{"status": "clean"}]}

    def test_conflicting_rows_are_both_kept(self):
        # This is the change. Previously `drop_duplicates(keep=False)` threw
        # both away at fetch time, so nothing downstream could tell that the
        # table was not m:1 here.
        snap = _decoration_df_to_lookup(
            _df([
                {"pt_root_id": 10, "status": "clean"},
                {"pt_root_id": 10, "status": "extended"},
            ])
        )
        assert snap == {10: [{"status": "clean"}, {"status": "extended"}]}

    def test_identical_duplicate_rows_are_also_kept(self):
        # Identical rows are still a violation of m:1 at the table level;
        # collapsing them here would be a judgement the fetch layer has no
        # business making.
        snap = _decoration_df_to_lookup(
            _df([
                {"pt_root_id": 10, "status": "clean"},
                {"pt_root_id": 10, "status": "clean"},
            ])
        )
        assert len(snap[10]) == 2

    def test_unusable_roots_are_still_dropped(self):
        # A missing or 0 root is not ambiguity, it is an unusable key —
        # there is nothing to preserve.
        snap = _decoration_df_to_lookup(
            _df([
                {"pt_root_id": 0, "status": "a"},
                {"pt_root_id": None, "status": "b"},
                {"pt_root_id": 10, "status": "c"},
            ])
        )
        assert list(snap) == [10]


class TestProjections:
    def test_unambiguous_rows_reproduces_the_old_behavior(self):
        snap = {10: [{"s": "a"}], 20: [{"s": "b"}, {"s": "c"}]}
        # A root with several rows contributes nothing — byte for byte what
        # `drop_duplicates(keep=False)` used to produce.
        assert unambiguous_rows(snap) == {10: {"s": "a"}}

    def test_ambiguous_roots_names_the_violations(self):
        snap = {10: [{"s": "a"}], 20: [{"s": "b"}, {"s": "c"}], 5: [{}, {}]}
        assert ambiguous_roots(snap) == [5, 20]  # sorted, for a stable sample

    def test_the_two_projections_partition_the_snapshot(self):
        snap = {10: [{"s": "a"}], 20: [{"s": "b"}, {"s": "c"}]}
        assert set(unambiguous_rows(snap)) | set(ambiguous_roots(snap)) == set(snap)
        assert not set(unambiguous_rows(snap)) & set(ambiguous_roots(snap))


class TestMergeCannotExpandRows:
    """The structural half of the invariant."""

    def _merge(self, base: pd.DataFrame, snapshot):
        from cave_data_viewer.api.services.decoration import TableSnapshot

        rows = unambiguous_rows(snapshot)
        cols: dict[str, None] = {}
        for rec in rows.values():
            for k in rec:
                cols.setdefault(k, None)
        snap = TableSnapshot(
            table="t", rows=rows, columns=tuple(cols), status="fresh",
            fetched_at=1.0, ambiguous=frozenset(ambiguous_roots(snapshot)),
        )
        out, stats = merge_decoration_columns(
            base, {"t": snap}, extract_join_ids(base, "pt_root_id"), order=["t"],
        )
        return out, stats, snap

    def test_row_count_is_unchanged_by_a_clean_decoration(self):
        base = _df([{"pt_root_id": 10}, {"pt_root_id": 20}])
        out, _, _ = self._merge(base, {10: [{"s": "a"}], 20: [{"s": "b"}]})
        assert len(out) == 2

    def test_row_count_is_unchanged_by_an_ambiguous_decoration(self):
        """Two decoration rows for one cell must not become two base rows."""
        base = _df([{"pt_root_id": 10}, {"pt_root_id": 20}])
        out, _, snap = self._merge(base, {10: [{"s": "a"}, {"s": "b"}], 20: [{"s": "c"}]})
        assert len(out) == 2
        # ...and the ambiguous cell is blank rather than arbitrarily picked.
        assert out["t.s"].tolist()[0] is None
        assert out["t.s"].tolist()[1] == "c"
        assert snap.ambiguous_root_count == 1

    def test_a_base_table_may_repeat_a_root(self):
        """The myelin case: several base rows per cell, all decorated."""
        base = _df([
            {"pt_root_id": 10, "segment": 1},
            {"pt_root_id": 10, "segment": 2},
            {"pt_root_id": 20, "segment": 1},
        ])
        out, stats, _ = self._merge(base, {10: [{"s": "a"}]})
        assert len(out) == 3
        assert out["t.s"].tolist()[:2] == ["a", "a"]
        assert stats["t"]["rows_matched"] == 2


def test_ambiguity_is_not_reported_as_a_plain_unmatched_row():
    """`rows_unmatched` means "no record for this root". An ambiguous root
    also lands there — it has no *usable* record — but the count that
    explains why is separate, because the two have the same visible symptom
    and different remedies."""
    from cave_data_viewer.api.services.decoration import TableSnapshot

    base = _df([{"pt_root_id": 10}, {"pt_root_id": 30}])
    snapshot = {10: [{"s": "a"}, {"s": "b"}]}  # 10 ambiguous, 30 absent
    snap = TableSnapshot(
        table="t", rows=unambiguous_rows(snapshot), columns=(), status="fresh",
        fetched_at=1.0, ambiguous=frozenset(ambiguous_roots(snapshot)),
    )
    _, stats = merge_decoration_columns(
        base, {"t": snap}, extract_join_ids(base, "pt_root_id"), order=["t"],
    )
    assert stats["t"]["rows_unmatched"] == 2
    # One of the two blanks is explainable, and the count is scoped to the
    # rows actually shown rather than to the whole table.
    assert stats["t"]["rows_ambiguous"] == 1
    assert stats["t"]["ambiguous_sample"] == ["10"]
