"""The per-datastack decoration disallow list.

A decoration pulls a WHOLE table from CAVE. Some tables (the synapse
table, per-synapse prediction tables, synapse-joined views) are far too
large for that, so the YAML names them in `decoration_disallow` and the
datastack's own synapse table is disallowed implicitly. These tests pin:

- config parsing / validation / the lists-replace merge rule;
- the shared check (listed, implicit synapse table, allowed, cold info
  cache, and the reader backstop that warms it);
- every request surface that can attach a decoration;
- `/tables` marking entries `decoratable`, and browsing a disallowed
  table still working.

Pure unit tests: CAVE-facing seams are monkeypatched.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
import yaml
from cachetools.keys import hashkey
from pydantic import ValidationError

from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services.datastack_config import (
    DatastackConfig,
    load_datastack_config,
)
from cave_data_viewer.api.services.decoration_tables import (
    cached_synapse_table,
    disallowed_decoration_tables,
    reject_disallowed_decoration_tables,
    validate_decoration_tables,
)

API = "/cave-diver/api/v1"
LISTED = "big_table"
LISTED_VIEW = "big_view"
SYNAPSE = "syn_t"


def _write_yaml(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False))


@pytest.fixture()
def app(tmp_path, monkeypatch):
    """App whose only datastack YAML is `ds.yaml` with a disallow list,
    and whose datastack-info cache already knows the synapse table."""
    from cave_data_viewer.api import create_app
    from cave_data_viewer.api.services import datastack_config as dc

    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", tmp_path / "no_repo_config")
    ds_dir = tmp_path / "datastacks"
    _write_yaml(ds_dir / "ds.yaml", {"decoration_disallow": [LISTED, LISTED_VIEW]})
    app = create_app()
    app.config["DATASTACK_CONFIG_DIR"] = str(ds_dir)
    app.extensions["dcv_datastack_info_cache"].set("ds", {"synapse_table": SYNAPSE})
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


def _assert_not_allowed(resp, tables):
    assert resp.status_code == 422, resp.get_json()
    body = resp.get_json()
    assert body["code"] == "decoration_table_not_allowed"
    assert body["details"]["tables"] == tables
    assert "table browser" in body["message"]


# --- config ----------------------------------------------------------------


def test_disallow_defaults_to_empty():
    assert DatastackConfig().decoration_disallow == []


def test_disallow_rejects_malformed_names():
    with pytest.raises(ValidationError):
        DatastackConfig.model_validate({"decoration_disallow": ["ok", "bad name;"]})


def test_disallow_dedupes_preserving_order():
    cfg = DatastackConfig.model_validate({"decoration_disallow": ["b", "a", "b"]})
    assert cfg.decoration_disallow == ["b", "a"]


def test_override_dir_replaces_the_list(tmp_path, monkeypatch):
    """Lists replace under the deep merge — an override restates the
    whole list, and `[]` genuinely clears it."""
    from cave_data_viewer.api import create_app
    from cave_data_viewer.api.services import datastack_config as dc

    base = tmp_path / "base"
    _write_yaml(base / "datastacks" / "ds.yaml", {"decoration_disallow": ["a", "b"]})
    override = tmp_path / "override"
    _write_yaml(override / "ds.yaml", {"decoration_disallow": ["c"]})
    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", base)
    app = create_app()
    app.config["DATASTACK_CONFIG_DIR"] = str(override)
    with app.app_context():
        assert load_datastack_config("ds").decoration_disallow == ["c"]


def test_v1dd_example_lists_the_known_offenders():
    root = Path(__file__).resolve().parents[1]
    data = yaml.safe_load((root / "config_v1dd/datastacks/v1dd.yaml").read_text())
    # A floor, not the exact list: operators add to it as offenders turn up.
    assert {
        "synapses_v1dd",
        "synapse_target_predictions_ssa",
        "connections_with_nuclei",
    } <= set(data["decoration_disallow"])


# --- shared check ----------------------------------------------------------


def test_listed_table_and_view_are_rejected(app):
    with app.app_context():
        with pytest.raises(ApiError) as caught:
            validate_decoration_tables("ds", 1, ["cell_type", LISTED, LISTED_VIEW])
    assert caught.value.status == 422
    assert caught.value.code == "decoration_table_not_allowed"
    assert caught.value.details["tables"] == [LISTED, LISTED_VIEW]


def test_synapse_table_is_rejected_without_being_listed(app):
    with app.app_context():
        with pytest.raises(ApiError) as caught:
            validate_decoration_tables("ds", 1, [SYNAPSE])
    assert caught.value.details["tables"] == [SYNAPSE]


def test_allowed_tables_pass(app):
    with app.app_context():
        assert validate_decoration_tables("ds", 1, ["cell_type", "nucleus"]) == [
            "cell_type",
            "nucleus",
        ]


def test_cold_info_cache_still_enforces_the_listed_entries(app):
    """Request validation is cache-only: with no cached info the implicit
    synapse entry is unknown (and passes), the YAML list still holds."""
    with app.app_context():
        app.extensions["dcv_datastack_info_cache"].clear()
        assert cached_synapse_table("ds") is None
        assert validate_decoration_tables("ds", 1, [SYNAPSE]) == [SYNAPSE]
        with pytest.raises(ApiError):
            validate_decoration_tables("ds", 1, [LISTED])


def test_cold_info_cache_check_without_a_factory_is_config_only(app):
    with app.app_context():
        app.extensions["dcv_datastack_info_cache"].clear()
        assert disallowed_decoration_tables("ds") == {LISTED, LISTED_VIEW}


class _InfoClient:
    def __init__(self, info):
        self.calls = 0
        self._info = info

        outer = self

        class _Info:
            def get_datastack_info(self):
                outer.calls += 1
                return outer._info

        self.info = _Info()


def test_reader_backstop_warms_a_cold_info_cache(app):
    """The whole-table readers pass a client factory, so a pod's first
    request still learns the synapse table before fetching anything."""
    fake = _InfoClient({"synapse_table": SYNAPSE})
    with app.app_context():
        app.extensions["dcv_datastack_info_cache"].clear()
        with pytest.raises(ApiError) as caught:
            reject_disallowed_decoration_tables(
                "ds", [SYNAPSE], client_factory=lambda: fake
            )
        assert caught.value.code == "decoration_table_not_allowed"
        assert cached_synapse_table("ds") == SYNAPSE
        # Second call is served from the now-warm cache.
        with pytest.raises(ApiError):
            reject_disallowed_decoration_tables(
                "ds", [SYNAPSE], client_factory=lambda: fake
            )
    assert fake.calls == 1


def test_backstop_skips_the_client_when_nothing_is_requested(app):
    def _boom():
        raise AssertionError("no tables → no client")

    with app.app_context():
        app.extensions["dcv_datastack_info_cache"].clear()
        reject_disallowed_decoration_tables("ds", [], client_factory=_boom)


@pytest.mark.parametrize("reader", ["lookup", "snapshot", "explorer"])
def test_every_whole_table_reader_refuses(app, reader):
    from cave_data_viewer.api.services.decoration import (
        lookup_decorations,
        snapshot_decorations,
    )
    from cave_data_viewer.api.services.embeddings.decoration_join import (
        get_decoration_table_snapshot,
    )

    def _no_cave():
        raise AssertionError("must refuse before touching CAVE")

    with app.app_context():
        with pytest.raises(ApiError) as caught:
            if reader == "lookup":
                lookup_decorations(
                    client_factory=_no_cave, ds="ds", mat_version=1,
                    soma_table=None, soma_root_id_column="pt_root_id",
                    root_ids=[1], decoration_tables=["cell_type", SYNAPSE],
                )
            elif reader == "snapshot":
                snapshot_decorations(
                    client_factory=_no_cave, ds="ds", mat_version=1,
                    tables=[LISTED_VIEW],
                )
            else:
                get_decoration_table_snapshot(
                    client_factory=_no_cave, ds="ds", mat_version=1, table=LISTED,
                )
    assert caught.value.code == "decoration_table_not_allowed"


def test_upstream_wrapper_does_not_mask_a_structured_refusal():
    from cave_data_viewer.api.services.upstream import raise_upstream_or_502

    err = ApiError(422, "decoration_table_not_allowed", "nope")
    with pytest.raises(ApiError) as caught:
        raise_upstream_or_502(err, "cave_upstream", "CAVE request failed")
    assert caught.value is err


# --- request surfaces ------------------------------------------------------


def test_connectivity_rejects(client):
    resp = client.post(
        f"{API}/datastacks/ds/neuron/864691135/connectivity?mat_version=1",
        json={"decoration_tables": [LISTED]},
    )
    _assert_not_allowed(resp, [LISTED])


def test_connectivity_rejects_the_synapse_table(client):
    resp = client.post(
        f"{API}/datastacks/ds/neuron/864691135/connectivity?mat_version=1",
        json={"decoration_tables": [SYNAPSE]},
    )
    _assert_not_allowed(resp, [SYNAPSE])


@pytest.fixture()
def rows_wire(monkeypatch):
    from cave_data_viewer.api.endpoints import table_rows as ep

    seen: dict = {}

    class FakeTableQuery:
        def __init__(self, *a, **k):
            seen["table"] = k.get("table", a[1] if len(a) > 1 else None)
            self.is_view = False

        def rows(self, **kwargs):
            return pd.DataFrame({"id": [1, 2], "pre_pt_root_id": [10, 20]})

    monkeypatch.setattr(ep, "TableQuery", FakeTableQuery)
    monkeypatch.setattr(ep, "request_client_or_401", lambda *a, **k: object())
    monkeypatch.setattr(ep, "check_live_allowed", lambda ds, mv: None)
    monkeypatch.setattr(ep, "cached_datastack_info", lambda ds, c: {})
    return seen


def test_table_browser_dec_rejects(client, rows_wire):
    resp = client.get(
        f"{API}/datastacks/ds/tables/cell_type/rows?mat_version=1&dec={LISTED_VIEW}"
    )
    _assert_not_allowed(resp, [LISTED_VIEW])


@pytest.mark.parametrize("table", [LISTED, SYNAPSE])
def test_browsing_a_disallowed_table_still_works(client, rows_wire, table):
    resp = client.get(f"{API}/datastacks/ds/tables/{table}/rows?mat_version=1")
    assert resp.status_code == 200, resp.get_json()
    assert len(resp.get_json()["rows"]) == 2


def test_plots_reject_explicit_decoration(client):
    resp = client.post(
        f"{API}/datastacks/ds/plots/anything?mat_version=1",
        json={"root_id": "1", "decoration_tables": [LISTED]},
    )
    _assert_not_allowed(resp, [LISTED])


def test_plots_reject_a_table_attached_by_a_cells_predicate(client):
    resp = client.post(
        f"{API}/datastacks/ds/plots/anything?mat_version=1"
        f"&cells={SYNAPSE}.size:gte:1",
        json={"root_id": "1"},
    )
    _assert_not_allowed(resp, [SYNAPSE])


@pytest.fixture()
def explorer_wire(monkeypatch):
    from cave_data_viewer.api.endpoints import embeddings as ep

    def _no_compute(**kw):
        raise AssertionError("must refuse before computing")

    monkeypatch.setattr(ep, "resolve_embedding_or_404", lambda *a: (None, None, None))
    monkeypatch.setattr(ep, "resolve_ft_or_404", lambda *a: (None, None, None))
    for name in ("compute_scatter", "compute_column", "compute_cells",
                 "compute_column_histogram"):
        monkeypatch.setattr(ep, name, _no_compute)


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "feature_tables/ft/embeddings/e/scatter"),
        ("get", "feature_tables/ft/column/ft.x"),
        ("get", "feature_tables/ft/column/ft.x/histogram"),
        ("post", "feature_tables/ft/cells"),
    ],
)
def test_explorer_routes_reject(client, explorer_wire, method, path):
    url = f"{API}/datastacks/ds/{path}?mat_version=1"
    if method == "get":
        resp = client.get(f"{url}&dec=cell_type,{LISTED}")
    else:
        resp = client.post(url, json={"mat_version": 1, "dec": ["cell_type", LISTED]})
    _assert_not_allowed(resp, [LISTED])


# --- recipes ---------------------------------------------------------------


@pytest.fixture()
def recipe_put(app, monkeypatch):
    from cave_data_viewer.api.endpoints import recipes as ep

    writes: list = []

    class Store:
        def list_yaml(self, prefix):
            return []

        def set_yaml(self, filename, value):
            writes.append(value)

    monkeypatch.setattr(ep, "_check_datastack", lambda ds: None)
    monkeypatch.setattr(ep, "_resolve_user", lambda: 123)
    monkeypatch.setattr(ep, "_resolve_store", lambda: Store())

    def _put(body: dict):
        with app.test_request_context(
            "/me/recipes/ds/personal-r1xx", method="PUT",
            data=yaml.safe_dump(body).encode(), content_type="application/yaml",
        ):
            return ep.put("ds", "personal-r1xx")

    return _put, writes


@pytest.mark.parametrize(
    "body,tables",
    [
        ({"kind": "connectivity", "title": "t", "decoration_tables": [LISTED]},
         [LISTED]),
        ({"kind": "connectivity", "title": "t", "cells": f"{SYNAPSE}.size:gte:1"},
         [SYNAPSE]),
        ({"kind": "explorer", "title": "t",
          "explorer": {"decoration_tables": [LISTED_VIEW]}}, [LISTED_VIEW]),
        ({"kind": "tables", "title": "t",
          "tables": {"table": "cell_type", "decoration_tables": [LISTED]}},
         [LISTED]),
    ],
)
def test_recipe_save_is_refused(recipe_put, body, tables):
    put, writes = recipe_put
    with pytest.raises(ApiError) as caught:
        put(body)
    assert caught.value.code == "decoration_table_not_allowed"
    assert caught.value.details["tables"] == tables
    assert writes == []


def test_recipe_browsing_a_disallowed_table_saves(recipe_put):
    """A tables recipe may *open* a disallowed table; it just can't
    attach one. A disabled (`~`) predicate attaches nothing either."""
    put, writes = recipe_put
    put({"kind": "tables", "title": "t", "tables": {"table": LISTED}})
    put({"kind": "connectivity", "title": "t", "cells": f"~{LISTED}.x:gte:1"})
    assert len(writes) == 2


# --- /tables listing -------------------------------------------------------


def test_tables_listing_marks_decoratable(app, client):
    cached = {
        "tables": [
            {"name": "cell_type", "kind": "table"},
            {"name": LISTED, "kind": "table"},
            {"name": SYNAPSE, "kind": "table"},
            {"name": LISTED_VIEW, "kind": "view"},
        ],
        "mat_version": 1,
        "effective_mat_version": 1,
    }
    with app.app_context():
        app.extensions["dcv_table_meta_cache"].set(
            hashkey("tables_and_views", "ds", 1), cached
        )
    resp = client.get(f"{API}/datastacks/ds/tables?mat_version=1")
    assert resp.status_code == 200
    flags = {t["name"]: t["decoratable"] for t in resp.get_json()["tables"]}
    assert flags == {
        "cell_type": True, LISTED: False, SYNAPSE: False, LISTED_VIEW: False,
    }
    # Computed per response: the cached payload is not rewritten, so a
    # YAML edit takes effect without waiting out the listing's TTL.
    assert "decoratable" not in cached["tables"][0]


# --- cdv-check-config ------------------------------------------------------


def test_check_config_flags_a_builtin_recipe_on_the_list(tmp_path, capsys):
    from cave_data_viewer.tools import check_config

    root = tmp_path / "bundle"
    _write_yaml(root / "datastacks" / "ds_x.yaml", {"decoration_disallow": [LISTED]})
    _write_yaml(
        root / "recipes" / "ds_x" / "bad.yaml",
        {"version": 1, "kind": "connectivity", "id": "bad", "title": "Bad",
         "decoration_tables": [LISTED]},
    )
    assert check_config.main(["--quiet", "--config-root", str(root)]) == 1
    assert "decoration_disallow" in capsys.readouterr().err
