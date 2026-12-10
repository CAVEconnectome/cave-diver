"""End-to-end parity: the decoration request paths serve the same records,
groups, ticket digests and poll deltas whether the caches hold the new
columnar objects or the old dicts — and the root -> cell_id bridge reads
a cached soma table instead of a bulk copy of it.

Pure unit tests: a GCS-less app, fake fetchers, no CAVE.
"""

from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from cave_data_viewer.api import create_app
from cave_data_viewer.api.services import cell_id as cell_id_mod
from cave_data_viewer.api.services import decoration as dec
from cave_data_viewer.api.services.cache_accessors import decoration_cache_key
from cave_data_viewer.api.services.columnar_lookup import DecorationTable, SomaLookup
from cave_data_viewer.api.services.datastack_config import DatastackConfig

R = 864691135000000000
DS, MV, SOMA, TBL = "ds_x", 1764, "soma_v1", "cell_types"

SOMA_DF = pd.DataFrame(
    {
        "id": [100, 101, 102, 103],
        "pt_root_id": [R + 1, R + 2, R + 2, R + 3],
        "pt_position_x": [1.0, 2.0, 3.0, 4.0],
        "pt_position_y": [1.0, 2.0, 3.0, 4.0],
        "pt_position_z": [1.0, 2.0, 3.0, np.nan],
    }
)
TABLE_DF = pd.DataFrame(
    {
        "id": [1, 2, 3, 4],
        "pt_root_id": [R + 1, R + 2, R + 2, R + 4],
        "cell_type": ["L4", "Sst", "Vip", "Pvalb"],
        "score": pd.array([3, None, 1, 2], dtype="Int64"),
    }
)
SOMA_DF_V2 = SOMA_DF.assign(id=[200, 101, 102, 203])
TABLE_DF_V2 = TABLE_DF.assign(cell_type=["L5", "Sst", "Vip", "Pvalb"])


def _as_dicts(value):
    """The old cache value for the same table."""
    if isinstance(value, DecorationTable):
        return {k: v for k, v in value.items()}
    if isinstance(value, SomaLookup):
        return {k: v for k, v in value.items()}
    return value


@pytest.fixture()
def app():
    app = create_app({"GCS_CACHE_BUCKET": None})
    yield app


def _service(app):
    svc = dec.DecorationService(app)
    app.extensions["dcv_decoration"] = svc
    return svc


def _run_lookup(app, *, columnar: bool, monkeypatch, stale: bool):
    """Seed both caches (stale or fresh), run `lookup_decorations`, then —
    when stale — let the queued refresh land and poll the ticket."""
    convert = (lambda v: v) if columnar else _as_dicts
    soma_v1 = convert(dec._soma_df_to_lookup(SOMA_DF, "pt_root_id"))
    table_v1 = convert(dec._decoration_df_to_lookup(TABLE_DF))
    monkeypatch.setattr(
        dec,
        "_fetch_num_soma_table",
        lambda *a, **k: convert(dec._soma_df_to_lookup(SOMA_DF_V2, "pt_root_id")),
    )
    monkeypatch.setattr(
        dec,
        "_fetch_decoration_table",
        lambda *a, **k: convert(dec._decoration_df_to_lookup(TABLE_DF_V2)),
    )
    svc = _service(app)
    try:
        with app.app_context():
            soft = app.config["CACHE_DECORATION_SOFT_TTL_SECONDS"]
            ts = time.time() - (soft + 5 if stale else 1)
            svc.cache_for("num_soma", False)._l1.set_with_timestamp(
                decoration_cache_key(DS, MV, SOMA), soma_v1, ts
            )
            svc.cache_for("table", False)._l1.set_with_timestamp(
                decoration_cache_key(DS, MV, TBL), table_v1, ts
            )
            served, groups, reval = dec.lookup_decorations(
                client_factory=lambda: object(),
                ds=DS,
                mat_version=MV,
                soma_table=SOMA,
                soma_root_id_column="pt_root_id",
                root_ids=[R + 1, R + 2, R + 3, R + 4, R + 5, R + 1],
                decoration_tables=[TBL],
            )
            poll = None
            if reval is not None:
                ticket = svc.tickets[reval["ticket_id"]]
                digests = dict(ticket["rows"])
                deadline = time.time() + 10
                while time.time() < deadline:
                    poll = svc.poll_ticket(reval["ticket_id"])
                    if poll["status"] == "ready":
                        break
                    time.sleep(0.02)
                reval = {"pending": reval["pending_root_ids"], "digests": digests}
            return served, groups, reval, poll
    finally:
        svc.executor.shutdown(wait=True)


@pytest.mark.parametrize("stale", [False, True])
def test_lookup_decorations_serves_identical_records(app, monkeypatch, stale):
    new = _run_lookup(app, columnar=True, monkeypatch=monkeypatch, stale=stale)
    old = _run_lookup(app, columnar=False, monkeypatch=monkeypatch, stale=stale)
    assert repr(new) == repr(old)
    served, groups, reval, poll = new
    assert (reval is not None) == stale
    assert groups == [
        {"name": SOMA, "kind": "soma", "columns": ["num_soma", "cell_id"]},
        {
            "name": TBL,
            "kind": "table",
            "columns": [f"{TBL}.cell_type", f"{TBL}.score"],
        },
    ]
    assert served[R + 1] == {
        "num_soma": 1,
        "cell_id": "100",
        "pt_position": [1.0, 1.0, 1.0],
        f"{TBL}.cell_type": "L4",
        f"{TBL}.score": 3,
    }
    # R+2 has two soma rows and two table rows: count only, no table value.
    assert served[R + 2] == {"num_soma": 2}
    assert served[R + 5] == {"num_soma": 0}
    if stale:
        assert poll["status"] == "ready"
        assert poll["deltas"][R + 1] == {
            "num_soma": 1,
            "cell_id": "200",
            f"{TBL}.cell_type": "L5",
            f"{TBL}.score": 3,
        }
        assert R + 2 not in poll["deltas"]  # unchanged digest


def test_snapshot_decorations_matches_for_columnar_and_dict(app):
    for columnar in (True, False):
        svc = _service(app)
        try:
            with app.app_context():
                value = dec._decoration_df_to_lookup(TABLE_DF)
                svc.cache_for("table", False).set(
                    decoration_cache_key(DS, MV, TBL),
                    value if columnar else _as_dicts(value),
                )
                snap = dec.snapshot_decorations(
                    client_factory=lambda: object(), ds=DS, mat_version=MV, tables=[TBL]
                )[TBL]
                result = (
                    repr(dict(snap.rows.items())),
                    snap.columns,
                    snap.ambiguous,
                    snap.status,
                )
        finally:
            svc.executor.shutdown(wait=True)
        if columnar:
            new = result
        else:
            assert result == new
    assert new[2] == frozenset({R + 2})


# ---------------------------------------------------------------------------
# root -> cell_id bridge
# ---------------------------------------------------------------------------


@pytest.fixture()
def _clear_cell_id_caches():
    cell_id_mod.clear_caches()
    yield
    cell_id_mod.clear_caches()


def test_soma_fetch_no_longer_bulk_copies_into_root_to_cell(
    app, monkeypatch, _clear_cell_id_caches
):
    monkeypatch.setattr(
        dec,
        "_fetch_num_soma_table",
        lambda *a, **k: dec._soma_df_to_lookup(SOMA_DF, "pt_root_id"),
    )
    svc = _service(app)
    try:
        with app.app_context():
            svc.load_cold(
                kind="num_soma", ds=DS, mat_version=MV, table=SOMA, client=object()
            )
            assert len(cell_id_mod._root_to_cell) == 0
    finally:
        svc.executor.shutdown(wait=True)


def test_root_to_cell_is_answered_from_a_cached_soma_table(
    app, monkeypatch, _clear_cell_id_caches
):
    """Same answers the bulk copy gave — single-soma root -> its cell id,
    multi-soma root -> None (ambiguous) — read from L1, no CAVE call. Only
    roots the soma table lacks fall through to the CAVE tables."""
    monkeypatch.setattr(
        dec,
        "_fetch_num_soma_table",
        lambda *a, **k: dec._soma_df_to_lookup(SOMA_DF, "pt_root_id"),
    )
    cfg = DatastackConfig.model_validate({"root_id_lookup_main_table": {"name": "nuc"}})
    queried: list = []

    class _Tables:
        def __getitem__(self, name):
            def factory(**filters):
                queried.append((name, filters))

                class _Q:
                    def query(self, **kw):
                        return pd.DataFrame({"pt_root_id": [R + 9], "id": [999]})

                return _Q()

            return factory

    class _Client:
        class materialize:
            tables = _Tables()

    svc = _service(app)
    try:
        with app.app_context():
            svc.load_cold(
                kind="num_soma", ds=DS, mat_version=MV, table=SOMA, client=object()
            )
            # Any mat_version (and live): a root id's cell id is frozen.
            out = cell_id_mod.root_ids_to_cell_ids(
                client=_Client(),
                cfg=cfg,
                mat_version="live",
                datastack=DS,
                root_ids=[R + 1, R + 2, R + 3],
            )
            assert out == {R + 1: 100, R + 2: None, R + 3: 103}
            assert queried == []

            out = cell_id_mod.root_ids_to_cell_ids(
                client=_Client(),
                cfg=cfg,
                mat_version=MV,
                datastack=DS,
                root_ids=[R + 1, R + 9],
            )
            assert out == {R + 1: 100, R + 9: 999}
            assert [f for _n, f in queried] == [{"pt_root_id": [R + 9]}]
            # Hits are promoted per root (request-sized), not table-sized.
            assert set(cell_id_mod._root_to_cell) == {
                (DS, R + 1),
                (DS, R + 2),
                (DS, R + 3),
                (DS, R + 9),
            }
    finally:
        svc.executor.shutdown(wait=True)


def test_bridge_ignores_live_soma_snapshots_and_other_datastacks(
    app, monkeypatch, _clear_cell_id_caches
):
    monkeypatch.setattr(
        dec,
        "_fetch_num_soma_table",
        lambda *a, **k: dec._soma_df_to_lookup(SOMA_DF, "pt_root_id"),
    )
    svc = _service(app)
    try:
        with app.app_context():
            svc.load_cold(
                kind="num_soma", ds=DS, mat_version="live", table=SOMA, client=object()
            )
            assert svc.soma_cell_ids_from_l1(DS, [R + 1]) == {}
            svc.load_cold(
                kind="num_soma", ds=DS, mat_version=MV, table=SOMA, client=object()
            )
            assert svc.soma_cell_ids_from_l1(DS, [R + 1]) == {R + 1: 100}
            assert svc.soma_cell_ids_from_l1("other_ds", [R + 1]) == {}
            # Evicted from L1 -> simply a miss.
            svc.cache_for("num_soma", False).clear()
            assert svc.soma_cell_ids_from_l1(DS, [R + 1]) == {}
    finally:
        svc.executor.shutdown(wait=True)
