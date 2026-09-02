"""Request-size ceilings.

Every cap here guards a path where one request body directly sizes the
work: a lookup batch becomes a CAVE query and a response dict, a
`feature_columns` list becomes an O(n²) covariance, a `limit` becomes
rows serialised into a browser. The contract in each case is a 422 with
a specific code — never a slow success.

Caps that reject must reject BEFORE any upstream client is built, so
these endpoint tests deliberately do no CAVE mocking: reaching CAVE at
all would fail the test by hanging or erroring differently.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services.embeddings import cells as cells_svc
from cave_data_viewer.api.services.embeddings import distance as distance_svc
from cave_data_viewer.api.services.embeddings import resolve as resolve_svc

LOOKUP_URL = "/cave-diver/api/v1/datastacks/ds/cell-ids/lookup"


def test_cell_id_lookup_caps_cell_ids(client):
    resp = client.post(LOOKUP_URL, json={"cell_ids": list(range(10_001))})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "too_many_ids"


def test_cell_id_lookup_caps_root_ids(client):
    resp = client.post(LOOKUP_URL, json={"root_ids": [str(i) for i in range(10_001)]})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "too_many_ids"


def test_cell_id_lookup_rejects_non_list_ids(client):
    resp = client.post(LOOKUP_URL, json={"cell_ids": "1,2,3"})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_ids"


def test_cell_id_lookup_still_requires_some_ids(client):
    resp = client.post(LOOKUP_URL, json={})
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "missing_ids"


def test_resolve_roots_caps_cell_ids():
    with pytest.raises(ApiError) as caught:
        resolve_svc.compute_resolve_roots(
            ds="ds",
            cfg=None,
            body={"cell_ids": list(range(10_001)), "mat_version": 1},
            client_factory=_exploding_factory,
        )
    assert caught.value.status == 422
    assert caught.value.code == "too_many_ids"


def test_find_cells_caps_root_ids():
    with pytest.raises(ApiError) as caught:
        resolve_svc.compute_find_cells(
            ds="ds",
            cfg=None,
            body={"root_ids": list(range(10_001)), "mat_version": 1},
            client_factory=_exploding_factory,
        )
    assert caught.value.status == 422
    assert caught.value.code == "too_many_ids"


def _exploding_factory():
    raise AssertionError("a rejected request must not build a CAVEclient")


def test_cells_lasso_selection_is_capped():
    with pytest.raises(ApiError) as caught:
        cells_svc.compute_cells(
            ds="ds",
            cfg=None,
            ft=None,
            feature_table_id="ft",
            body={"cell_ids": list(range(10_001))},
            seed_raw_fallback=None,
            client_factory=_exploding_factory,
            mat_version=1,
            decoration_tables=[],
        )
    assert caught.value.status == 422
    assert caught.value.code == "too_many_ids"


def test_cells_limit_constant_is_bounded():
    assert cells_svc._MAX_CELLS_LIMIT == 50_000
    assert cells_svc._MAX_SELECTION_IDS == 10_000


def test_distance_limits_are_lowered():
    assert distance_svc._DEFAULT_DISTANCE_LIMIT == 20_000
    assert distance_svc._MAX_DISTANCE_LIMIT == 200_000
    assert distance_svc._MAX_FEATURE_COLUMNS == 64


def _distance_body(**overrides):
    body = {"cell_ids": [1, 2, 3]}
    body.update(overrides)
    return body


def _call_distance(body):
    # `ft` / `src` are only touched after body validation, so a rejected
    # body never dereferences them.
    return distance_svc.compute_distance_to_set_payload(
        ds="ds", cfg=None, src=None, ft=None, feature_table_id="ft", body=body
    )


def test_distance_rejects_limit_above_the_ceiling():
    with pytest.raises(ApiError) as caught:
        _call_distance(_distance_body(limit=200_001))
    assert caught.value.status == 422
    assert caught.value.code == "invalid_limit"


def test_distance_caps_feature_columns():
    with pytest.raises(ApiError) as caught:
        _call_distance(
            _distance_body(feature_columns=[f"f{i}" for i in range(65)])
        )
    assert caught.value.status == 422
    assert caught.value.code == "invalid_feature_columns"
