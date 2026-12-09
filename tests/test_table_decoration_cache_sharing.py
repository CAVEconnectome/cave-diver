"""The table browser and `/neuron` connectivity share one decoration cache.

`snapshot_decorations` (table browser) and `lookup_decorations`
(connectivity) are separate readers over the *same* store: the same
`cache_for("table", live)` instance and the same
`decoration_cache_key(ds, mat_version, table)`. That's deliberate — a
proofreading table warmed by a connectivity request should cost the table
browser nothing, and vice versa, at both the L1 and GCS L2 tiers.

The sharing is easy to break silently, because the key includes
`mat_version` and the two endpoints obtain it differently. `/connectivity`
passes `request.args.get("mat_version")` straight through — a *string*. If
the rows endpoint normalized it to an int for the cache key, both surfaces
would keep working, each just quietly maintaining its own copy, doubling
CAVE traffic and L2 storage with no test failing. Hence these tests.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api import create_app
from cave_data_viewer.api.services.cache_accessors import decoration_cache_key
from cave_data_viewer.api.services.decoration import (
    DecorationService,
    snapshot_decorations,
)


@pytest.fixture()
def app():
    return create_app({"GCS_CACHE_BUCKET": None})


@pytest.fixture()
def service(app):
    svc = DecorationService(app)
    app.extensions["dcv_decoration"] = svc
    try:
        with app.app_context():
            yield svc
    finally:
        svc.executor.shutdown(wait=False)


def _boom():
    raise AssertionError(
        "snapshot_decorations built a CAVE client for an entry that was "
        "already cached — the cache key must match what lookup_decorations uses"
    )


class TestKeyIdentity:
    def test_string_and_int_mat_versions_are_different_keys(self):
        """The trap this module exists for.

        Not asserting that this *should* be true — it's a property of
        `decoration_cache_key`, which does no coercion. It's asserted so
        the consequence is documented: whichever form connectivity uses,
        the rows endpoint must use byte-identically.
        """
        assert decoration_cache_key("ds", "1300", "t") != decoration_cache_key("ds", 1300, "t")

    def test_key_is_stable_for_the_same_inputs(self):
        assert decoration_cache_key("ds", "1300", "t") == decoration_cache_key("ds", "1300", "t")


class TestSharing:
    def test_snapshot_reads_an_entry_written_under_the_string_form(self, service):
        """A `/connectivity`-shaped write is a `/rows` cache hit.

        `mat_version` here is the string the query param actually carries.
        """
        mv = "1300"
        table = "proofreading_status_and_strategy"
        cache = service.cache_for("table", live=False)
        cache.set(decoration_cache_key("minnie", mv, table), {10: [{"status_axon": True}]})

        out = snapshot_decorations(
            client_factory=_boom,  # a fetch would mean a cache miss
            ds="minnie",
            mat_version=mv,
            tables=[table],
        )
        assert out[table].status == "fresh"
        assert out[table].rows == {10: {"status_axon": True}}
        assert out[table].columns == ("status_axon",)

    def test_a_different_mat_version_is_a_miss_not_a_false_hit(self, service):
        """Version isolation still holds — sharing must not leak across
        materializations, or a v1300 request would show v1901 annotations."""
        table = "prf"
        cache = service.cache_for("table", live=False)
        cache.set(decoration_cache_key("minnie", "1300", table), {10: [{"s": 1}]})

        with pytest.raises(AssertionError, match="already cached"):
            snapshot_decorations(
                client_factory=_boom, ds="minnie", mat_version="1901", tables=[table],
            )

    def test_live_and_materialized_caches_are_separate_instances(self, service):
        """Live decorations drift; materialized ones don't. They must not
        share a store even when the version number coincides."""
        assert service.cache_for("table", live=True) is not service.cache_for("table", live=False)
        assert service.cache_for("table", live=False) is service.cache_for("table", live=False)


class TestSnapshotShape:
    def test_columns_exclude_pt_position(self, service):
        cache = service.cache_for("table", live=False)
        cache.set(
            decoration_cache_key("minnie", "1300", "soma"),
            {10: [{"num_soma": 1, "pt_position": [1, 2, 3]}]},
        )
        out = snapshot_decorations(
            client_factory=_boom, ds="minnie", mat_version="1300", tables=["soma"],
        )
        assert out["soma"].columns == ("num_soma",)

    def test_columns_union_across_sparse_records(self, service):
        cache = service.cache_for("table", live=False)
        cache.set(
            decoration_cache_key("minnie", "1300", "t"),
            {1: [{"a": 1}], 2: [{"b": 2}]},
        )
        out = snapshot_decorations(
            client_factory=_boom, ds="minnie", mat_version="1300", tables=["t"],
        )
        assert set(out["t"].columns) == {"a", "b"}

    def test_blank_table_names_are_skipped(self, service):
        out = snapshot_decorations(
            client_factory=_boom, ds="minnie", mat_version="1300", tables=["", "  " and ""],
        )
        assert out == {}

    def test_empty_table_list_makes_no_client(self, service):
        assert snapshot_decorations(
            client_factory=_boom, ds="minnie", mat_version="1300", tables=[],
        ) == {}


# --- endpoint-level guard ----------------------------------------------------
#
# The tests above pin `snapshot_decorations`' own behavior. This one pins the
# thing that actually regressed during development: the *endpoint* must hand
# the mat_version to `snapshot_decorations` in byte-identically the form
# `/connectivity` uses, or the two surfaces silently maintain parallel copies.

class _FakeTableQuery:
    """Stand-in for `TableQuery` — one row with a joinable root_id."""

    def __init__(self, *args, **kwargs):
        self.is_view = False

    def rows(self, **kwargs):
        import pandas as pd

        return pd.DataFrame({"id": [1], "pt_root_id": [10]})


def test_rows_endpoint_keys_decorations_the_way_connectivity_does(
    client, monkeypatch,
):
    """`/connectivity` reads `request.args.get("mat_version")` and passes
    that value straight through to `lookup_decorations`, so it is a
    **string**. `/rows` must do the same.

    Normalizing to an int here would still *work* — it would just key a
    second, parallel set of snapshots, doubling CAVE traffic and L2
    storage with nothing failing. That is exactly the kind of regression a
    timing-based check misses.
    """
    from cave_data_viewer.api.endpoints import table_rows as ep

    seen: dict = {}

    def fake_snapshot_decorations(*, client_factory, ds, mat_version, tables):
        seen["mat_version"] = mat_version
        seen["type"] = type(mat_version).__name__
        return {}

    monkeypatch.setattr(ep, "snapshot_decorations", fake_snapshot_decorations)
    monkeypatch.setattr(ep, "TableQuery", _FakeTableQuery)
    monkeypatch.setattr(ep, "request_client_or_401", lambda *a, **k: object())
    monkeypatch.setattr(ep, "make_request_client_factory", lambda *a, **k: (lambda: object()))
    monkeypatch.setattr(ep, "validate_decoration_tables", lambda ds, mv, raw: list(raw or []))
    monkeypatch.setattr(ep, "check_live_allowed", lambda ds, mv: None)
    monkeypatch.setattr(ep, "cached_datastack_info", lambda ds, c: {})

    resp = client.get(
        "/cave-diver/api/v1/datastacks/minnie/tables/t/rows"
        "?mat_version=1300&dec=prf"
    )
    assert resp.status_code == 200, resp.get_json()

    assert seen["mat_version"] == "1300", (
        "the rows endpoint changed the mat_version's form before keying "
        "decoration snapshots; connectivity passes the raw query-param "
        "string, so this would fork the cache"
    )
    assert seen["type"] == "str"

    # The *reported* version is still the concrete integer — that field is
    # for the SPA, and is deliberately not the cache-key form.
    assert resp.get_json()["decorations"]["mat_version_used"] == 1300
