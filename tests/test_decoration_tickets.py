"""Contract tests for the decoration SWR ticket store.

The ticket flow is the hand-off between a request that served stale
decorations and the SPA poll that collects the corrected values. Three
things about it are easy to break and expensive when broken:

1. **Readiness.** Ready means "the cache entry is newer than the one this
   request served", not "newer than the moment the ticket was minted".
   The mint-time watermark loses to any refresh that lands first — which
   the dedup in `RevalidationExecutor.submit` makes routine — and a
   ticket that can never become ready polls until the client gives up.
2. **Concurrency.** `TTLCache` is not thread-safe and every gthread
   worker writes to it.
3. **Memory.** Up to 4096 live tickets; each one holding its served
   partner map would be megabytes apiece.

The service is exercised directly rather than through the endpoint —
these are properties of `DecorationService`, and constructing one only
needs a Flask app.
"""

from __future__ import annotations

import threading
import time

import pytest

from cave_data_viewer.api import create_app
from cave_data_viewer.api.services.decoration import (
    _TICKET_REFRESH_DEADLINE_SECONDS,
    DecorationService,
)


@pytest.fixture()
def service():
    """A DecorationService on a GCS-less app (every cache is L1-only)."""
    app = create_app({"GCS_CACHE_BUCKET": None})
    svc = DecorationService(app)
    try:
        with app.app_context():
            yield svc
    finally:
        svc.executor.shutdown(wait=False)


def _cache_key(ds, mv, table):
    from cave_data_viewer.api.services.cache_accessors import decoration_cache_key

    return decoration_cache_key(ds, mv, table)


def _mint(service, *, served, soma_served_at=None, table_served_at=None,
          soma_table="soma_v1", minted_at=None):
    return service.mint_ticket(
        ds="ds_x",
        mat_version=1764,
        soma_table=soma_table,
        served=served,
        soma_included=soma_table is not None,
        soma_served_at=soma_served_at,
        table_served_at=table_served_at or {},
        minted_at=time.time() if minted_at is None else minted_at,
    )


# --- Readiness ----------------------------------------------------------------


def test_refresh_that_lands_before_mint_still_becomes_ready(service):
    """The defect this contract exists to prevent: with a mint-time
    watermark, a refresh completing during the request left the ticket
    permanently `in_flight` because `fetched_at < minted_at`."""
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)

    # What the request read: an old snapshot saying num_soma=1.
    served_at = time.time() - 100
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)

    # The background refresh lands *before* the ticket is minted.
    cache.set(key, {7: {"num_soma": 2}})

    ticket = _mint(
        service,
        served={7: {"num_soma": 1}},
        soma_served_at=served_at,
        # Minted last, as it is in `lookup_decorations`.
        minted_at=time.time(),
    )

    resp = service.poll_ticket(ticket)
    assert resp["status"] == "ready"
    assert resp["deltas"] == {7: {"num_soma": 2}}


def test_stale_source_with_no_refresh_yet_is_in_flight(service):
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)
    served_at = time.time() - 10
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)

    ticket = _mint(service, served={7: {"num_soma": 1}}, soma_served_at=served_at)

    assert service.poll_ticket(ticket)["status"] == "in_flight"


def test_re_staled_refresh_is_still_ready(service):
    """Readiness is a timestamp comparison, not a freshness check: a
    refreshed value that immediately re-stales under a short soft TTL
    would never let the ticket become ready if we asked for "fresh"."""
    cache = service.cache_for("num_soma", live=False)
    cache.soft_ttl = 0  # everything reads "stale" immediately
    cache._l1.soft_ttl = 0
    key = _cache_key("ds_x", 1764, "soma_v1")

    served_at = time.time() - 50
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)
    ticket = _mint(service, served={7: {"num_soma": 1}}, soma_served_at=served_at)
    cache.set(key, {7: {"num_soma": 2}})

    assert service.poll_ticket(ticket)["status"] == "ready"


def test_fresh_sources_do_not_gate_readiness(service):
    """A table that was a fresh hit at request time is already final; the
    poll must not wait on a refresh that was never queued for it."""
    soma_key = _cache_key("ds_x", 1764, "soma_v1")
    tbl_key = _cache_key("ds_x", 1764, "cell_type_v1")
    service.cache_for("num_soma", live=False).set(soma_key, {7: {"num_soma": 1}})
    service.cache_for("table", live=False).set(tbl_key, {7: {"cell_type": "5P-IT"}})

    # Nothing recorded as stale → nothing to wait for.
    ticket = _mint(service, served={7: {"num_soma": 1}})
    assert service.poll_ticket(ticket)["status"] == "ready"


def test_stale_decoration_table_gates_and_then_delivers_its_delta(service):
    tbl_key = _cache_key("ds_x", 1764, "cell_type_v1")
    tcache = service.cache_for("table", live=False)
    served_at = time.time() - 30
    tcache._l1.set_with_timestamp(
        tbl_key, {7: {"cell_type": "old"}}, served_at
    )

    ticket = _mint(
        service,
        served={7: {"num_soma": 1, "cell_type_v1.cell_type": "old"}},
        soma_table=None,
        table_served_at={"cell_type_v1": served_at},
    )
    assert service.poll_ticket(ticket)["status"] == "in_flight"

    tcache.set(tbl_key, {7: [{"cell_type": "new"}]})
    resp = service.poll_ticket(ticket)
    assert resp["status"] == "ready"
    assert resp["deltas"] == {7: {"cell_type_v1.cell_type": "new"}}


def test_unchanged_values_produce_no_delta(service):
    """A refresh that returns identical data ships nothing on the wire."""
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)
    served_at = time.time() - 60
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1, "cell_id": "42"}}, served_at)

    ticket = _mint(
        service,
        # `pt_position` is served but never revisited by a poll — it must
        # not make the row look changed.
        served={7: {"num_soma": 1, "cell_id": "42", "pt_position": [1.0, 2.0, 3.0]}},
        soma_served_at=served_at,
    )
    cache.set(key, {7: {"num_soma": 1, "cell_id": "42"}})

    resp = service.poll_ticket(ticket)
    assert resp["status"] == "ready"
    assert resp["deltas"] == {}


# --- Unknown vs expired -------------------------------------------------------


def test_unknown_ticket_is_distinct_from_expired(service):
    """A poll routed to a pod that never minted the ticket reports
    `unknown`; it says nothing about whether a refresh landed."""
    assert service.poll_ticket("nonexistent")["status"] == "unknown"


def test_ticket_past_its_deadline_reports_expired(service):
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)
    served_at = time.time() - 10
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)

    ticket = _mint(
        service,
        served={7: {"num_soma": 1}},
        soma_served_at=served_at,
        minted_at=time.time() - _TICKET_REFRESH_DEADLINE_SECONDS - 1,
    )
    # The ticket still exists — the refresh simply never landed.
    assert service.poll_ticket(ticket)["status"] == "expired"


def test_expired_ticket_still_becomes_ready_if_the_refresh_lands(service):
    """`expired` describes the refresh, not the ticket's existence; data
    that did arrive is still served."""
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)
    served_at = time.time() - 500
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)
    ticket = _mint(
        service,
        served={7: {"num_soma": 1}},
        soma_served_at=served_at,
        minted_at=time.time() - _TICKET_REFRESH_DEADLINE_SECONDS - 1,
    )
    cache.set(key, {7: {"num_soma": 3}})

    resp = service.poll_ticket(ticket)
    assert resp["status"] == "ready"
    assert resp["deltas"] == {7: {"num_soma": 3}}


# --- Memory -------------------------------------------------------------------


def test_ticket_does_not_retain_the_served_rows(service):
    """Tickets keep a per-root digest, never the record. 4096 live tickets
    × a full partner map is megabytes per ticket."""
    served = {
        rid: {
            "num_soma": 1,
            "cell_id": str(rid),
            "cell_type_v1.cell_type": "a-long-cell-type-label",
            "pt_position": [1.0, 2.0, 3.0],
        }
        for rid in range(500)
    }
    ticket_id = _mint(service, served=served, soma_served_at=time.time() - 5)
    ticket = service.tickets[ticket_id]

    assert "served" not in ticket
    rows = ticket["rows"]
    assert set(rows) == set(served)
    assert all(isinstance(v, int) for v in rows.values())

    # Nothing anywhere in the ticket holds a served value.
    flat = repr(ticket)
    assert "a-long-cell-type-label" not in flat
    assert "pt_position" not in flat


# --- Concurrency --------------------------------------------------------------


def test_concurrent_mint_and_poll_from_many_threads(service):
    """`TTLCache` is not thread-safe and every gthread worker touches the
    ticket store. Unsynchronized, this races on the internal links and
    raises `KeyError` / `RuntimeError` under load."""
    key = _cache_key("ds_x", 1764, "soma_v1")
    cache = service.cache_for("num_soma", live=False)
    served_at = time.time() - 20
    cache._l1.set_with_timestamp(key, {7: {"num_soma": 1}}, served_at)
    cache.set(key, {7: {"num_soma": 2}})  # refresh already landed → ready

    errors: list[BaseException] = []
    statuses: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(16)

    def worker() -> None:
        start.wait(timeout=5)
        try:
            for _ in range(40):
                ticket = _mint(
                    service,
                    served={7: {"num_soma": 1}},
                    soma_served_at=served_at,
                )
                resp = service.poll_ticket(ticket)
                with lock:
                    statuses.append(resp["status"])
                service.poll_ticket("never-minted")
        except BaseException as exc:  # noqa: BLE001 — the point is to catch any
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f"ticket store raced: {errors[:3]}"
    assert len(statuses) == 16 * 40
    assert set(statuses) == {"ready"}


# --- L1-only reads ------------------------------------------------------------


def test_poll_never_falls_through_to_l2(service):
    """A poll is on a timer in every open tab; letting it fall through to
    GCS after an L1 eviction turns each one into a network round-trip for
    a value that cannot be the refresh being waited on."""
    cache = service.cache_for("num_soma", live=False)
    reads: list = []

    class ExplodingL2:
        def get(self, key):
            reads.append(key)
            raise AssertionError("poll must not read L2")

        def set(self, key, value, fetched_at):
            pass

    cache._l2 = ExplodingL2()

    # Nothing in L1 at all: the layered `get_with_meta` would consult L2.
    ticket = _mint(
        service,
        served={7: {"num_soma": 1}},
        soma_served_at=time.time() - 10,
    )
    assert service.poll_ticket(ticket)["status"] == "in_flight"
    assert reads == []


# --- stats / cold-path single-flight -------------------------------------------


def test_stats_reports_the_live_ticket_count(service):
    assert service.stats() == {"tickets": 0}
    _mint(service, served={1: {"num_soma": 1}}, soma_served_at=time.time() - 5)
    _mint(service, served={2: {"num_soma": 2}}, soma_served_at=time.time() - 5)
    assert service.stats() == {"tickets": 2}


def test_load_cold_collapses_concurrent_misses_to_one_fetch(service, monkeypatch):
    """A cold pod under load used to run one full CAVE snapshot query per
    concurrent request for the same table."""
    import cave_data_viewer.api.services.decoration as decoration_mod

    calls: list = []
    lock = threading.Lock()

    def _slow_fetch(client, table, mat_version, **kwargs):
        with lock:
            calls.append(table)
        time.sleep(0.05)
        return {1: {"cell_type": "pyr"}}

    monkeypatch.setattr(decoration_mod, "_fetch_decoration_table", _slow_fetch)

    barrier = threading.Barrier(8)
    results: list = []

    def _worker():
        barrier.wait(timeout=5)
        results.append(
            service.load_cold(
                kind="table",
                ds="ds_x",
                mat_version=1764,
                table="cell_types",
                client=object(),
            )
        )

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert calls == ["cell_types"], "one leader, one CAVE query"
    assert results == [{1: {"cell_type": "pyr"}}] * 8
    # The value was stored through the normal `set` path.
    assert service.cache_for("table", live=False).get(
        _cache_key("ds_x", 1764, "cell_types")
    )[0] == {1: {"cell_type": "pyr"}}


def test_refresh_cache_still_overwrites_a_warm_entry(service, monkeypatch):
    """`refresh_cache` is the revalidation writer — it must NOT be
    single-flighted against the existing (stale but servable) value, or a
    background refresh would refresh nothing."""
    import cave_data_viewer.api.services.decoration as decoration_mod

    version = {"n": 0}

    def _fetch(client, table, mat_version, **kwargs):
        version["n"] += 1
        return {1: {"cell_type": f"v{version['n']}"}}

    monkeypatch.setattr(decoration_mod, "_fetch_decoration_table", _fetch)

    first = service.load_cold(
        kind="table", ds="ds_x", mat_version=1764,
        table="cell_types", client=object(),
    )
    assert first == {1: {"cell_type": "v1"}}
    # A second cold load is a hit — no refetch.
    assert service.load_cold(
        kind="table", ds="ds_x", mat_version=1764,
        table="cell_types", client=object(),
    ) == {1: {"cell_type": "v1"}}
    # But refresh_cache re-queries and replaces.
    assert service.refresh_cache(
        kind="table", ds="ds_x", mat_version=1764,
        table="cell_types", client=object(),
    ) == {1: {"cell_type": "v2"}}
    assert service.cache_for("table", live=False).get(
        _cache_key("ds_x", 1764, "cell_types")
    )[0] == {1: {"cell_type": "v2"}}


# --- table-only tickets (the table browser) ---------------------------------
#
# `mint_table_ticket` is the first caller to pass `soma_table=None`. That
# branch existed but had no coverage: `poll_ticket` skips the soma read and
# the `comparable` check has to still line up (both sides `soma_included`
# false), or every poll would emit every record as a delta forever.

@pytest.fixture()
def registered_service():
    """A DecorationService **registered on the app**.

    `mint_table_ticket` resolves the service through
    `current_app.extensions["dcv_decoration"]`, so an unregistered instance
    would mint into the one `create_app` installed and every poll here would
    read an empty store and report `unknown`.

    Deliberately a new name rather than shadowing the module-level `service`
    fixture: a same-name redefinition replaces it for *every* test in the
    module, not just the ones below it.
    """
    app = create_app({"GCS_CACHE_BUCKET": None})
    svc = DecorationService(app)
    app.extensions["dcv_decoration"] = svc
    try:
        with app.app_context():
            yield svc
    finally:
        svc.executor.shutdown(wait=False)


def _table_ticket(service, *, served, table_served_at, ds="ds_x", mv=1764):
    from cave_data_viewer.api.services.decoration import mint_table_ticket

    return mint_table_ticket(
        ds=ds, mat_version=mv, served=served, table_served_at=table_served_at,
    )


def test_table_only_ticket_goes_in_flight_then_ready(registered_service):
    """The lifecycle, end to end, with no soma table in play."""
    cache = registered_service.cache_for("table", live=False)
    key = _cache_key("ds_x", 1764, "prf")
    cache.set(key, {10: [{"status": "old"}]})
    served_at = cache.get_full(key)[2]

    ticket = _table_ticket(
        registered_service,
        served={10: {"prf.status": "old"}},
        table_served_at={"prf": served_at},
    )

    # The background refresh has not landed yet.
    assert registered_service.poll_ticket(ticket)["status"] == "in_flight"

    cache.set(key, {10: [{"status": "new"}]})
    result = registered_service.poll_ticket(ticket)
    assert result["status"] == "ready"
    assert result["deltas"] == {10: {"prf.status": "new"}}


def test_table_only_ticket_is_minted_on_the_wall_clock(registered_service):
    """`poll_ticket` computes expiry as `time.time() - minted_at`.

    Minting with `time.monotonic()` (seconds since boot) makes that
    difference ~1.8e9 seconds, so the ticket reports `expired` on its very
    first poll and the SPA gives up immediately — silently, because
    `expired` is a normal terminal state. Asserting the freshly-minted
    ticket is NOT expired pins the clock choice.
    """
    cache = registered_service.cache_for("table", live=False)
    key = _cache_key("ds_x", 1764, "prf")
    cache.set(key, {10: [{"status": "old"}]})
    ticket = _table_ticket(
        registered_service,
        served={10: {"prf.status": "old"}},
        table_served_at={"prf": cache.get_full(key)[2]},
    )
    assert registered_service.poll_ticket(ticket)["status"] != "expired"

    stored = registered_service.tickets[ticket]
    assert abs(time.time() - stored["minted_at"]) < 5, (
        "minted_at is not on the wall clock; poll_ticket's expiry check "
        "compares it against time.time()"
    )


def test_table_only_ticket_reports_no_delta_when_values_are_unchanged(registered_service):
    """A refresh that lands with identical values must produce no wire
    traffic — the digest comparison has to line up across the
    `soma_included=False` projection."""
    cache = registered_service.cache_for("table", live=False)
    key = _cache_key("ds_x", 1764, "prf")
    cache.set(key, {10: [{"status": "same"}]})
    ticket = _table_ticket(
        registered_service,
        served={10: {"prf.status": "same"}},
        table_served_at={"prf": cache.get_full(key)[2]},
    )
    # Re-store the same value: `fetched_at` advances, contents don't.
    cache.set(key, {10: [{"status": "same"}]})
    result = registered_service.poll_ticket(ticket)
    assert result["status"] == "ready"
    assert result["deltas"] == {}


def test_table_only_ticket_waits_on_every_stale_table(registered_service):
    """Two stale tables: one refresh landing is not enough."""
    cache = registered_service.cache_for("table", live=False)
    keys = {t: _cache_key("ds_x", 1764, t) for t in ("a", "b")}
    for t, k in keys.items():
        cache.set(k, {10: [{"v": "old"}]})
    ticket = _table_ticket(
        registered_service,
        served={10: {"a.v": "old", "b.v": "old"}},
        table_served_at={t: cache.get_full(k)[2] for t, k in keys.items()},
    )
    cache.set(keys["a"], {10: [{"v": "new"}]})
    assert registered_service.poll_ticket(ticket)["status"] == "in_flight"
    cache.set(keys["b"], {10: [{"v": "new"}]})
    assert registered_service.poll_ticket(ticket)["status"] == "ready"
