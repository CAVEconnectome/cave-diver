"""The `/stats` endpoint.

Two things worth locking down: that the sweep over `app.extensions` finds
every cache (a new `dcv_*_cache` extension should appear without anyone
touching the endpoint), and that every cache renders with the same eleven
keys — a stats page that has to branch per cache kind is a stats page
nobody reads.
"""

from __future__ import annotations

CACHE_STAT_KEYS = {
    "entries",
    "maxsize",
    "bytes",
    "budget_evictions",
    "hits_l1",
    "hits_l2",
    "misses",
    "sets",
    "l2_writes",
    "l2_write_drops",
    "single_flight_waits",
}


def test_stats_shape(client):
    resp = client.get("/cave-diver/api/v1/stats")
    assert resp.status_code == 200
    body = resp.get_json()

    assert body["version"]
    assert isinstance(body["uptime_s"], (int, float))
    assert isinstance(body["caches"], dict) and body["caches"]
    assert isinstance(body["revalidators"], dict)
    # No GCS bucket configured in tests, so there is no L2 writer to report.
    assert body["l2_writer"] is None
    assert body["tickets"] == 0
    assert body["cold_fetch_pool"]["max_workers"] == 8


def test_every_cache_reports_the_same_counters(client):
    caches = client.get("/cave-diver/api/v1/stats").get_json()["caches"]
    for name, stats in caches.items():
        assert set(stats) == CACHE_STAT_KEYS, name


def test_decoration_caches_are_included_by_mode(client):
    """The decoration service owns its four caches as attributes, not as
    app extensions, so the generic sweep cannot see them — they are wired
    in explicitly and must not go missing."""
    caches = client.get("/cave-diver/api/v1/stats").get_json()["caches"]
    for expected in (
        "decoration_num_soma_mat",
        "decoration_num_soma_live",
        "decoration_table_mat",
        "decoration_table_live",
    ):
        assert expected in caches


def test_stats_reflects_cache_activity(app, client):
    """The counters are the live ones, not a fresh snapshot object."""
    app.extensions["dcv_table_meta_cache"].set(("versions", "ds"), {"versions": [1]})
    stats = client.get("/cave-diver/api/v1/stats").get_json()["caches"]["table_meta"]
    assert stats["sets"] == 1
    assert stats["entries"] == 1


def test_revalidators_are_reported_separately_from_caches(client):
    body = client.get("/cave-diver/api/v1/stats").get_json()
    assert set(body["revalidators"]) == {"catalog", "decoration"}
    assert set(body["revalidators"]["catalog"]) == {
        "in_flight",
        "submitted",
        "failed",
    }
    # Executors expose `stats()` too; the sweep must not render one as a
    # cache with eight absent counters.
    assert "catalog_revalidator" not in body["caches"]
    assert "l2_writer" not in body["caches"]
