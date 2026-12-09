"""Join-column resolution for decoration merging on the table browser.

Decoration snapshots are keyed by root_id, so merging them onto an
arbitrary CAVE table means picking *which* root_id column of that table is
the join key. Three of the four outcomes are refusals, and the refusals
matter more than the happy path: a synapse table has both
`pre_pt_root_id` and `post_pt_root_id`, and silently picking one would
label every merged value as belonging to the wrong side of the synapse.

Pure — no Flask, no CAVE client.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.services.tables import (
    AmbiguousJoinColumn,
    NoJoinColumn,
    find_root_id_columns,
    resolve_join_column,
    validate_join_column_name,
)


class TestAutoPick:
    def test_prefers_pt_root_id_over_other_candidates(self):
        # The CAVE convention for "the root this annotation is attached to".
        cols = ["id", "target_id_root_id", "pt_root_id", "valid"]
        assert resolve_join_column(cols) == "pt_root_id"

    def test_picks_the_sole_root_id_column(self):
        assert resolve_join_column(["id", "pt_ref_root_id"]) == "pt_ref_root_id"

    def test_bare_root_id_is_a_candidate(self):
        assert resolve_join_column(["id", "root_id"]) == "root_id"

    def test_ambiguous_when_several_and_no_preference(self):
        with pytest.raises(AmbiguousJoinColumn) as exc:
            resolve_join_column(["id", "pre_pt_root_id", "post_pt_root_id"])
        # Candidates ride along so the endpoint can offer them in the 422.
        assert exc.value.candidates == ["pre_pt_root_id", "post_pt_root_id"]

    def test_no_root_id_column_at_all(self):
        with pytest.raises(NoJoinColumn):
            resolve_join_column(["id", "volume", "cell_type"])

    def test_empty_column_list(self):
        with pytest.raises(NoJoinColumn):
            resolve_join_column([])


class TestExplicit:
    def test_explicit_choice_wins_over_pt_root_id(self):
        cols = ["pt_root_id", "post_pt_root_id"]
        assert resolve_join_column(cols, "post_pt_root_id") == "post_pt_root_id"

    def test_explicit_resolves_what_would_be_ambiguous(self):
        cols = ["pre_pt_root_id", "post_pt_root_id"]
        assert resolve_join_column(cols, "pre_pt_root_id") == "pre_pt_root_id"

    def test_explicit_missing_from_frame_raises_keyerror(self):
        # Distinct from the shape check: the name is well-formed but this
        # table doesn't have it. Only knowable after the query.
        with pytest.raises(KeyError):
            resolve_join_column(["pt_root_id"], "nope_root_id")


class TestNameShape:
    @pytest.mark.parametrize(
        "name", ["root_id", "pt_root_id", "pre_pt_root_id", "post_pt_root_id",
                 "pt_ref_root_id", "a_root_id"],
    )
    def test_accepts_root_id_shapes(self, name):
        assert validate_join_column_name(name) == name

    @pytest.mark.parametrize(
        "name",
        [
            "id",                # the primary key is not a root id
            "cell_id",           # a cell id is not a root id
            "pt_supervoxel_id",  # supervoxel, not root
            "volume",
            "root_id_extra",     # suffix must be exactly _root_id
            "pt_root_id ",       # trailing space handled by strip, but...
            "",
            "pt.root_id",        # dots would break the merged-key namespace
            "pt-root_id",
        ],
    )
    def test_rejects_non_root_id_shapes(self, name):
        if name.strip() == "pt_root_id":
            # `strip()` makes this one legal; asserted separately below.
            assert validate_join_column_name(name) == "pt_root_id"
            return
        with pytest.raises(ValueError):
            validate_join_column_name(name)

    def test_strips_surrounding_whitespace(self):
        assert validate_join_column_name("  pt_root_id  ") == "pt_root_id"

    def test_rejects_an_overlong_name(self):
        with pytest.raises(ValueError):
            validate_join_column_name("x" * 200 + "_root_id")


def test_find_root_id_columns_preserves_frame_order():
    cols = ["id", "post_pt_root_id", "volume", "pre_pt_root_id"]
    assert find_root_id_columns(cols) == ["post_pt_root_id", "pre_pt_root_id"]
