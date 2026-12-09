"""Connectivity request validation + the per-direction partner cap.

The three body fields validated here each flow into an upstream or
pandas call: `decoration_tables` becomes one CAVE query per name,
`synapse_aggregation_rules` becomes `groupby[col].agg(name)` — pandas
dispatches a bare string to a method, so an unconstrained value is
"call any groupby method from the request body" — and `synapse_columns`
becomes a projection.

The partner cap bounds the response itself: a hub cell's 30k-partner
tail is almost all 1-synapse partners nobody scrolls to, and every one
of them costs a decoration-table lookup and a wire record.
"""

from __future__ import annotations

import pandas as pd
import pytest
from cachetools.keys import hashkey

from cave_data_viewer.api.services.neuron import _apply_partner_cap, connectivity_bundle
from cave_data_viewer.api.services.datastack_config import SpatialConfig
from cave_data_viewer.api.services.spatial import build_spatial_provider

URL = "/cave-diver/api/v1/datastacks/ds/neuron/864691135/connectivity?mat_version=1"


def _post(client, body):
    return client.post(URL, json=body)


# --- decoration_tables -------------------------------------------------------

def test_decoration_tables_must_be_a_list(client):
    resp = _post(client, {"decoration_tables": "cell_type"})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_decoration_tables"


def test_decoration_tables_are_count_capped(client):
    resp = _post(client, {"decoration_tables": [f"t{i}" for i in range(17)]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_decoration_tables"


@pytest.mark.parametrize(
    "name", ["../etc/passwd", "table name", "", "a" * 200, 7, None]
)
def test_decoration_table_names_must_look_like_cave_tables(client, name):
    resp = _post(client, {"decoration_tables": [name]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_decoration_tables"


def test_unknown_decoration_table_is_rejected_when_the_table_list_is_cached(app):
    """Membership is checked against CAVE's real table set, which
    `/datastacks/<ds>/tables` has already cached by the time the SPA can
    offer a decoration picker."""
    with app.app_context():
        app.extensions["dcv_table_meta_cache"].set(
            hashkey("tables_and_views", "ds", 1),
            {"tables": [{"name": "cell_type"}, {"name": "nucleus"}]},
        )
    resp = app.test_client().post(URL, json={"decoration_tables": ["not_a_table"]})

    assert resp.status_code == 422
    body = resp.get_json()
    assert body["code"] == "unknown_decoration_table"
    assert body["details"]["unknown_tables"] == ["not_a_table"]


# --- synapse_aggregation_rules ----------------------------------------------

def test_aggregation_rules_must_be_a_mapping(client):
    resp = _post(client, {"synapse_aggregation_rules": [{"column": "size", "agg": "sum"}]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_aggregation_rules"


def test_aggregation_rules_are_count_capped(client):
    rules = {f"c{i}": {"column": "size", "agg": "sum"} for i in range(17)}
    resp = _post(client, {"synapse_aggregation_rules": rules})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_aggregation_rules"


@pytest.mark.parametrize(
    "rule",
    [
        {"column": "size"},                       # missing agg
        {"agg": "sum"},                           # missing column
        {"column": "size", "agg": "apply"},       # not in the allowlist
        {"column": "size", "agg": "__reduce__"},  # arbitrary attribute
        {"column": "size; drop", "agg": "sum"},   # invalid column
        {"column": "size", "agg": "sum", "x": 1},  # extra field
        "sum",                                    # not an object
    ],
)
def test_bad_aggregation_rules_are_rejected(client, rule):
    resp = _post(client, {"synapse_aggregation_rules": {"mean_size": rule}})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_aggregation_rules"


def test_aggregation_rule_output_name_must_be_a_column_identifier(client):
    resp = _post(
        client,
        {"synapse_aggregation_rules": {"bad name": {"column": "size", "agg": "sum"}}},
    )
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_aggregation_rules"


# --- synapse_columns ---------------------------------------------------------

def test_synapse_columns_must_be_a_list(client):
    resp = _post(client, {"synapse_columns": "size"})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_synapse_columns"


def test_synapse_columns_are_count_capped(client):
    resp = _post(client, {"synapse_columns": [f"c{i}" for i in range(33)]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_synapse_columns"


def test_synapse_column_names_must_be_identifiers(client):
    resp = _post(client, {"synapse_columns": ["size", "drop table"]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_synapse_columns"


# --- partner cap -------------------------------------------------------------

def _partners(n: int) -> pd.DataFrame:
    """Aggregated-partner frame, num_syn descending — the shape
    `_aggregate_inner` returns."""
    return pd.DataFrame(
        {"root_id": list(range(n)), "num_syn": list(range(n, 0, -1))}
    )


def test_partner_cap_keeps_the_strongest_partners():
    pin, pout, cap, total_in, total_out = _apply_partner_cap(
        _partners(10), _partners(3), 4
    )

    assert len(pin) == 4
    # Top-N by synapse count, not an arbitrary slice.
    assert pin["num_syn"].tolist() == [10, 9, 8, 7]
    assert len(pout) == 3  # under the cap, untouched
    assert cap == {"max_partners": 4, "truncated_in": True, "truncated_out": False}
    # Totals stay pre-cap so `summary` still reports the true partner count.
    assert (total_in, total_out) == (10, 3)


def test_partner_cap_is_per_direction():
    _pin, _pout, cap, _ti, _to = _apply_partner_cap(_partners(9), _partners(9), 4)
    assert cap["truncated_in"] and cap["truncated_out"]


def test_partner_cap_noop_below_the_ceiling():
    pin, pout, cap, total_in, total_out = _apply_partner_cap(
        _partners(3), _partners(2), 5000
    )
    assert len(pin) == 3 and len(pout) == 2
    assert cap == {"max_partners": 5000, "truncated_in": False, "truncated_out": False}
    assert (total_in, total_out) == (3, 2)


def test_partner_cap_disabled_reports_null_ceiling():
    pin, pout, cap, _ti, _to = _apply_partner_cap(_partners(10), None, 0)
    assert len(pin) == 10
    assert pout is None
    assert cap == {
        "max_partners": None,
        "truncated_in": False,
        "truncated_out": False,
    }


class _StubNeuronQuery:
    """Minimal stand-in for `NeuronQuery`.

    `connectivity_bundle` only reaches the attributes below when there's
    no soma table and no decoration tables — which is exactly the slice
    this test needs (the cap is applied before enrichment).
    """

    datastack = "ds"
    root_id = 864691135
    mat_version = 1
    synapse_table = "synapses"
    soma_table = None
    soma_root_id_column = "pt_root_id"
    synapse_aggregation_rules: dict = {}
    timestamp_for_consistency = None
    timestamp_used = None

    def __init__(self, n_in: int, n_out: int) -> None:
        self._in = _partners(n_in)
        self._out = _partners(n_out)

    def partners_in(self, *, stages=None):
        return self._in

    def partners_out(self, *, stages=None):
        return self._out

    def soma_summary(self):
        return {"num_soma": 1, "soma_pt_position": None}

    def _synapse_df(self, direction, *, stages=None):
        return pd.DataFrame({"x": []})


def test_bundle_reports_the_partner_cap(app):
    with app.test_request_context("/"):
        payload = connectivity_bundle(
            _StubNeuronQuery(12, 3),
            include=["partners_in", "partners_out", "summary"],
            spatial_provider=build_spatial_provider(SpatialConfig()),
            max_partners=5,
        )

    assert payload["partner_cap"] == {
        "max_partners": 5,
        "truncated_in": True,
        "truncated_out": False,
    }
    assert len(payload["partners_in"]) == 5
    assert len(payload["partners_out"]) == 3
    # `summary` keeps the true partner counts; `partner_cap` is what says
    # how many rows actually shipped.
    assert payload["summary"]["num_partners_in"] == 12
    assert payload["summary"]["num_partners_out"] == 3


def test_partner_cap_handles_missing_directions():
    pin, pout, cap, total_in, total_out = _apply_partner_cap(None, None, 10)
    assert pin is None and pout is None
    assert (total_in, total_out) == (0, 0)
    assert cap["truncated_in"] is False
