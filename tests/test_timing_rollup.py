"""The `cave_ms` / `cache_l2_ms` / `processing_ms` split.

`processing_ms` is a residual — `total - cave - l2` — and is documented as
in-process work: aggregation, plot building, serialization, framework. That
makes the CAVE classifier load-bearing in one direction: a CAVE round-trip
whose stage isn't recognised doesn't just go missing from `cave_ms`, it is
actively reported as in-process compute.

That is what happened to the `datastacks` blueprint. The classifier matched
an explicit tuple of four stage names, so `/tables` and `/versions` — the
slowest endpoints in the service — logged `cave_ms: 0.0` and attributed
multi-second CAVE waits to `processing_ms`. The rule is now the `*_query`
naming convention, and these tests pin it so a new CAVE call is classified
by construction rather than by remembering to edit a list.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.services.timing import (
    _classify_cache_l2_ms,
    _classify_cave_ms,
    _is_cave_stage,
    _stage_base,
)


@pytest.mark.parametrize(
    "stage",
    [
        # The four that predate the convention.
        "synapse_query[post]",
        "soma_query",
        "decoration_query[cell_type]",
        "datastack_info_query",
        # The datastacks blueprint, previously all misattributed.
        "versions_query",
        "tables_query",
        "tables_metadata_query",
        "views_query",
        "view_metadata_query",
        "mat_versions_query",
        # Round-trip that isn't shaped like a query.
        "cave_client_init",
    ],
)
def test_cave_round_trips_are_classified(stage):
    assert _is_cave_stage(stage)


@pytest.mark.parametrize(
    "stage",
    [
        # Cache hits short-circuit before any CAVE call. Counting these
        # would inflate cave_ms on exactly the requests that avoided it.
        "soma_l1_hit",
        "synapse_l2_hit[post]",
        "datastack_info_l1_hit",
        "spatial_features_l1_hit",
        "table_cache_hit",
        # Enclosing / in-process stages.
        "endpoint_setup",
        "plot_endpoint_setup",
        "build_unified_frame",
        "aggregate_partners[in]",
        "apply_cell_filters",
        "attach_decoration_columns",
        "attach_spatial_columns",
        "plot_builder[histogram]",
        "plot_finalize",
        "plot_to_json",
        "lookup_decorations",
    ],
)
def test_non_cave_stages_are_not_classified(stage):
    assert not _is_cave_stage(stage)


def test_enclosing_setup_stage_does_not_double_count_the_client_init():
    """`endpoint_setup` wraps `cave_client_init`. Only the inner stage is
    CAVE-classified; classifying both would double-count the same wall time
    and drive `processing_ms` to its zero floor."""
    stages = {"endpoint_setup": 1210.0, "cave_client_init": 1180.0}
    assert _classify_cave_ms(stages) == 1180.0


def test_stage_base_strips_the_variant_label():
    assert _stage_base("synapse_query[post]") == "synapse_query"
    assert _stage_base("soma_query") == "soma_query"


def test_repeated_stages_accumulate_as_a_list_and_sum():
    """Two calls with one name are stored as a list; the rollup sums them."""
    assert _classify_cave_ms({"synapse_query[post]": [2210.4, 11.8]}) == 2222.2


def test_l2_and_cave_rollups_are_disjoint():
    """An `_l2_hit` stage belongs to `cache_l2_ms` alone — if it counted as
    CAVE too, a cold-pod L2 promotion would be billed twice and read as an
    upstream problem."""
    stages = {"synapse_l2_hit[post]": 62.4, "synapse_query[pre]": 2100.2}
    assert _classify_cave_ms(stages) == 2100.2
    assert _classify_cache_l2_ms(stages) == 62.4


def test_a_new_query_stage_needs_no_classifier_edit():
    """The regression guard: the failure mode was a CAVE call whose stage
    name nobody added to a list. Any future `<thing>_query` is covered."""
    assert _is_cave_stage("some_future_thing_query")
    assert _classify_cave_ms({"some_future_thing_query": 42.0}) == 42.0
