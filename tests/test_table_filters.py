"""`parse_filters` turns query params into CAVE filter kwargs.

Everything it emits is spread into
`client.materialize.tables[name](**filters)`, an attrs-generated class
whose fields are the table's own columns. A param that isn't shaped like
a column name — or that collides with one of caveclient's own query
keywords — used to surface as a `TypeError` deep inside caveclient and
get relayed to the caller as a 502 `cave_upstream`. That reads as "CAVE
is down" for what is a request bug, so the collision is caught here
instead, as a 422 `invalid_filter`.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services.tables import (
    _RESERVED_FILTER_KEYS,
    parse_filters,
)

ROWS_URL = "/cave-diver/api/v1/datastacks/ds/tables/t/rows"


# --- the shapes that must keep working ---------------------------------------

def test_equality_filter():
    assert parse_filters({"cell_type": "23P"}) == {"cell_type": "23P"}


def test_in_filter_splits_on_comma():
    assert parse_filters({"cell_type": "23P,5P-IT"}) == {
        "cell_type": ["23P", "5P-IT"]
    }


def test_range_filter_builds_an_op_dict():
    assert parse_filters({"n_syn__gt": "5", "n_syn__lte": "10"}) == {
        "n_syn": {">": 5, "<=": 10}
    }


def test_endpoint_reserved_params_are_not_filters():
    """`offset` / `limit` / friends belong to the route, not to CAVE, and
    are skipped before the name check ever runs."""
    assert parse_filters(
        {
            "offset": "0",
            "limit": "100",
            "mat_version": "661",
            "is_view": "true",
            "select_columns": "id,pt_root_id",
            "split_positions": "true",
        }
    ) == {}


def test_underscore_prefixed_columns_are_allowed_when_not_reserved():
    assert parse_filters({"_my_col": "1"}) == {"_my_col": 1}


# --- the shapes that must be refused -----------------------------------------

@pytest.mark.parametrize(
    "key",
    ["9col", "col-name", "col name", "col.name", "", "a" * 65, "col;drop"],
)
def test_malformed_filter_names_are_rejected(key):
    with pytest.raises(ApiError) as caught:
        parse_filters({key: "1"})
    assert caught.value.status == 422
    assert caught.value.code == "invalid_filter"


@pytest.mark.parametrize(
    "key",
    [
        "desired_resolution",
        "timestamp",
        "metadata",
        "merge_reference",
        "random_sample",
        "log_warning",
        "filter_in_dict",
        "datastack_name",
        "materialization_version",
        "_base_table",
    ],
)
def test_caveclient_query_kwargs_are_reserved(key):
    with pytest.raises(ApiError) as caught:
        parse_filters({key: "1"})
    assert caught.value.status == 422
    assert caught.value.code == "invalid_filter"


def test_range_suffix_does_not_smuggle_a_reserved_name():
    """`?limit__gt=5` is the same collision as `?limit=5`, one suffix
    removed — the *stripped* name is what becomes a CAVE kwarg."""
    with pytest.raises(ApiError) as caught:
        parse_filters({"random_sample__gt": "5"})
    assert caught.value.status == 422
    assert caught.value.code == "invalid_filter"


def test_reserved_set_is_at_least_the_baseline():
    """The reserved set is baseline ∪ introspected caveclient signatures.
    Introspection may only widen it — a caveclient rename must never open
    a hole."""
    assert {"select_columns", "desired_resolution", "timestamp"} <= (
        _RESERVED_FILTER_KEYS
    )


# --- endpoint wiring ---------------------------------------------------------

def test_rows_endpoint_reports_invalid_filter_as_422(client):
    """Rejection happens before any CAVE client is built, so this test
    needs no upstream mocking."""
    resp = client.get(f"{ROWS_URL}?desired_resolution=4")
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_filter"


# --- decoration params are the endpoint's, never CAVE's ----------------------

def test_decoration_params_are_not_forwarded_as_filters():
    """`dec` / `dec_join_column` / `dec_filter` drive decoration merging and
    are consumed by the endpoint itself.

    If any leaked into `parse_filters` it would reach CAVE as a column
    kwarg and surface as a 502 from deep inside caveclient. Reserving them
    has a cost worth stating: a table with a real column named `dec`
    becomes unfilterable on it. The `dec_` prefix keeps that surface
    narrow, and no CAVE schema in practice uses these names.
    """
    assert parse_filters({
        "dec": "proofreading_status_and_strategy",
        "dec_join_column": "pt_root_id",
        "dec_filter": "prf.status_axon:eq:t",
    }) == {}


def test_decoration_params_do_not_disturb_real_filters():
    assert parse_filters({
        "dec": "prf",
        "cell_type": "BC",
        "volume__gte": "100",
    }) == {"cell_type": "BC", "volume": {">=": 100}}


def test_dotted_filter_names_are_still_rejected():
    """Merged (`<table>.<col>`) predicates use the `?dec_filter=` clause
    grammar, applied post-merge in pandas. They must never open a dotted
    path through the SQL-side filter parser — a dotted key here would
    become an invalid CAVE column kwarg, and the two filter families have
    different semantics (NA-fails-every-op, bool coercion) that must not be
    silently conflated. See the `col.name` case in the parametrize above.
    """
    with pytest.raises(ApiError) as caught:
        parse_filters({"proofreading_status_and_strategy.status_axon": "t"})
    assert caught.value.code == "invalid_filter"
