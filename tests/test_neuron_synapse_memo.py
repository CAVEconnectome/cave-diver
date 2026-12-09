"""Live mode must not re-query CAVE once per call site.

`NeuronQuery._cache_key` returns None in live mode, so the synapse cache
is bypassed there by design (a "live" mat_version is not a key you can
safely persist under). Before the per-instance memo that meant every one
of the six call sites — partners_in/out, the median-distance pass, the
spatial-feature bundle, the summary counts, link building — re-ran a
full-width CAVE synapse query for the same direction.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.neuron import NeuronQuery


class _FakeQueryFactory:
    def __init__(self, counter: dict, own_col: str, root_id: int):
        self._counter = counter
        self._own_col = own_col
        self._root_id = root_id

    def _frame(self) -> pd.DataFrame:
        partner_col = (
            "pre_pt_root_id" if self._own_col == "post_pt_root_id"
            else "post_pt_root_id"
        )
        return pd.DataFrame(
            {
                self._own_col: [self._root_id] * 4,
                # 0 (unassigned) and the root itself (autapse) are both
                # dropped by `_synapse_df`; two real partners survive.
                partner_col: [10, 20, 0, self._root_id],
                "size": [1, 2, 3, 4],
            }
        )

    def query(self, **kwargs):
        self._counter["mat"] += 1
        return self._frame()

    def live_query(self, timestamp, **kwargs):
        self._counter["live"] += 1
        return self._frame()


class _FakeTables:
    def __init__(self, counter: dict, root_id: int):
        self._counter = counter
        self._root_id = root_id

    def __getitem__(self, _table_name):
        def _factory(**filters):
            own_col = next(iter(filters))
            return _FakeQueryFactory(self._counter, own_col, self._root_id)

        return _factory


class _FakeClient:
    def __init__(self, counter: dict, root_id: int):
        self.materialize = type(
            "Mat", (), {"tables": _FakeTables(counter, root_id)}
        )()

    class info:  # noqa: N801 — mirrors CAVEclient's attribute shape
        @staticmethod
        def get_datastack_info():
            return {"synapse_table": "synapses", "soma_table": None}


def _nq(counter: dict, mat_version):
    root_id = 864691135
    return NeuronQuery(
        _FakeClient(counter, root_id),
        root_id,
        datastack="test_ds",
        mat_version=mat_version,
        synapse_table="synapses",
        soma_table=None,
    )


def test_live_mode_queries_cave_once_per_direction():
    counter = {"live": 0, "mat": 0}
    nq = _nq(counter, "live")

    # Every call site that touches synapses, in the order a live
    # connectivity request hits them.
    nq.partners_in()
    nq.partners_out()
    nq._synapse_df("post")
    nq._synapse_df("pre")
    assert int(nq._synapse_df("post").shape[0]) == 2
    assert int(nq._synapse_df("pre").shape[0]) == 2

    assert counter == {"live": 2, "mat": 0}


def test_memo_is_per_instance_not_global():
    """A second request (a fresh NeuronQuery) must re-read live data —
    the memo's lifetime is the request's, not the process's."""
    counter = {"live": 0, "mat": 0}
    _nq(counter, "live").partners_in()
    _nq(counter, "live").partners_in()
    assert counter["live"] == 2


def test_autapses_and_unassigned_partners_are_dropped():
    counter = {"live": 0, "mat": 0}
    nq = _nq(counter, "live")
    df = nq._synapse_df("post")
    assert sorted(df["pre_pt_root_id"].tolist()) == [10, 20]
