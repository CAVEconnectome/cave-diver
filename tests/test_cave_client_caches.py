"""Server-metadata caching on the CAVEclient construction path.

Client construction is per-request and was the single largest cost in the
service — ~980ms warm, all of it re-fetching answers the pod already had.
The lookups involved (info payload, per-service API and software versions,
the materialization version list) describe the *deployment*, not the caller,
so caveclient caches them process-wide once asked.

The cache itself lives upstream in `caveclient.servermeta`; these tests cover
this service's side of the contract: that we turn it on, that we point its
knobs at the right env vars, and that a stale entry is corrected by a cold
refresh rather than by waiting out a TTL.

Upstream collapsed that surface ("Simplify server metadata cache to
module-level functions"): the per-category TTLs became `ttl_slow` /
`ttl_fast`, and `metadata_timeout`, `eager_server_version` and the counter
registry were removed outright. These tests follow the new surface, and
`test_removed_env_vars_are_reported_not_silently_ignored` pins the one
consequence a deployment can actually feel — env vars that used to mean
something now don't.
"""

from __future__ import annotations

import pytest
from caveclient import servermeta

from cave_data_viewer.api import cave


@pytest.fixture(autouse=True)
def _restore_cache_config():
    """Cache config is process-wide; leave it as we found it."""
    servermeta.disable_server_cache()
    yield
    servermeta.disable_server_cache()


def test_cache_is_enabled_with_our_ttls(monkeypatch):
    monkeypatch.delenv("CDV_CAVE_METADATA_CACHE", raising=False)
    cfg = cave.configure_server_metadata_cache()

    assert cfg["enabled"] is True
    # Short by design: a new materialization should become visible promptly,
    # and `_pin_mat_version` covers the window in between.
    assert cfg["ttl_fast"] == 300.0
    # The slow bucket now covers the info payload, API versions, service
    # versions and table metadata under one TTL. It takes the SHORTEST of
    # the values this service used to set individually (info and server
    # version, both 1h) rather than the longest, so collapsing the buckets
    # cannot make anything staler than before.
    assert cfg["ttl_slow"] == 3_600.0


def test_info_is_shared_across_users_by_default():
    """Any user who can reach a datastack sees the same info payload, so one
    lookup serves all of them. CAVE auth remains the security boundary and
    every data request still carries the caller's own token."""
    cfg = cave.configure_server_metadata_cache()
    assert cfg["token_scoped"] is False


def test_entries_can_be_scoped_per_token(monkeypatch):
    """Escape hatch for a deployment where tokens in one process have
    genuinely different permissions on the same datastack.

    Renamed from `..._INFO`: upstream scopes every datastack-scoped entry
    by token, not just the info payload."""
    monkeypatch.setenv("CDV_CAVE_TOKEN_SCOPED", "1")
    assert cave.configure_server_metadata_cache()["token_scoped"] is True


def test_the_metadata_timeout_is_still_enforced_upstream():
    """The knob went away; the bound did not.

    Worth pinning because "no longer configurable" is easy to misread as
    "no longer applied" — which would mean a server that accepts
    connections but never answers could block a worker thread during client
    construction.
    """
    assert servermeta.METADATA_TIMEOUT == 30.0
    cfg = cave.configure_server_metadata_cache()
    assert cfg["metadata_timeout"] == 30.0


def test_table_metadata_is_cached_even_with_the_switch_off(monkeypatch):
    """Table and version metadata are in `ALWAYS_ON` — cached regardless of
    our setting, as they were before the cache existed. Pinned so a future
    reader doesn't assume disabling the cache makes every lookup cold."""
    assert servermeta.CATEGORY_TABLES_METADATA in servermeta.ALWAYS_ON
    assert servermeta.CATEGORY_TABLE_METADATA in servermeta.ALWAYS_ON
    # ...and the version *list* is not, so our ttl_fast actually governs it.
    assert servermeta.CATEGORY_MAT_VERSIONS not in servermeta.ALWAYS_ON


def test_cache_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("CDV_CAVE_METADATA_CACHE", "0")
    assert cave.configure_server_metadata_cache()["enabled"] is False


def test_ttls_are_configurable(monkeypatch):
    monkeypatch.setenv("CDV_CAVE_SLOW_CACHE_TTL_SECONDS", "60")
    monkeypatch.setenv("CDV_CAVE_VERSIONS_CACHE_TTL_SECONDS", "15")
    cfg = cave.configure_server_metadata_cache()
    assert cfg["ttl_slow"] == 60.0
    assert cfg["ttl_fast"] == 15.0


def test_removed_env_vars_are_reported_not_silently_ignored(monkeypatch):
    """A deployment that still sets a now-meaningless var should be able to
    see that from `startup_summary`, rather than wonder why its TTL stopped
    applying."""
    monkeypatch.setenv("CDV_CAVE_INFO_CACHE_TTL_SECONDS", "60")
    monkeypatch.setenv("CDV_CAVE_METADATA_TIMEOUT_SECONDS", "5")
    cfg = cave.configure_server_metadata_cache()
    assert set(cfg["ignored_env"]) == {
        "CDV_CAVE_INFO_CACHE_TTL_SECONDS",
        "CDV_CAVE_METADATA_TIMEOUT_SECONDS",
    }


def test_no_ignored_env_reported_when_none_are_set(monkeypatch):
    for name in (
        "CDV_CAVE_API_VERSIONS_CACHE_TTL_SECONDS",
        "CDV_CAVE_SERVER_VERSION_CACHE_TTL_SECONDS",
        "CDV_CAVE_INFO_CACHE_TTL_SECONDS",
        "CDV_CAVE_MAT_VERSION_METADATA_TTL_SECONDS",
        "CDV_CAVE_METADATA_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    assert cave.configure_server_metadata_cache()["ignored_env"] == []


# --- the cold-refresh contract ----------------------------------------------


class _PinnableMat:
    """A materialize client whose version setter validates against whatever
    `valid` currently holds — standing in for a version list that moved."""

    def __init__(self, valid):
        self.valid = valid
        self.version_value = None
        self.attempts = 0

    @property
    def version(self):
        return self.version_value

    @version.setter
    def version(self, v):
        self.attempts += 1
        if v not in self.valid:
            raise ValueError("Version not in materialized database")
        self.version_value = v


def test_pin_retries_once_after_invalidating_a_stale_version_list(monkeypatch):
    """A materialization published inside the TTL window would otherwise be
    rejected against a merely out-of-date list."""
    mat = _PinnableMat(valid=[])
    seen = {}

    def _invalidate(server_address=None):
        seen["server_address"] = server_address
        mat.valid = [1562]  # the cold lookup finds the new version
        return 1

    _assert_matches_real_signature(_invalidate, servermeta.invalidate_server_cache)
    monkeypatch.setattr(servermeta, "invalidate_server_cache", _invalidate)
    cave._pin_mat_version(mat, "v1dd", 1562)

    assert mat.version_value == 1562
    assert mat.attempts == 2
    # Upstream dropped per-datastack and per-category invalidation, so the
    # retry now clears the whole process's cached server metadata. Coarser
    # than before; acceptable only because this path runs solely when a
    # version was actually rejected.
    assert seen["server_address"] is None


def test_pin_reports_a_genuinely_bad_version(monkeypatch):
    """The retry must not swallow the error when a cold list still rejects
    it — that is a real user-facing 'no such version'."""
    mat = _PinnableMat(valid=[1561])
    monkeypatch.setattr(servermeta, "invalidate_server_cache", lambda server_address=None: 0)

    with pytest.raises(ValueError, match="not in materialized database"):
        cave._pin_mat_version(mat, "v1dd", 9999)
    assert mat.attempts == 2


def test_refresh_client_caches_scopes_to_a_server(monkeypatch):
    calls = {}

    def _invalidate(server_address=None):
        calls.update(server_address=server_address)
        return 3

    _assert_matches_real_signature(_invalidate, servermeta.invalidate_server_cache)
    monkeypatch.setattr(servermeta, "invalidate_server_cache", _invalidate)
    assert cave.refresh_client_caches("https://global.daf-apis.com") == 3
    assert calls == {"server_address": "https://global.daf-apis.com"}


def _assert_matches_real_signature(fake, real) -> None:
    """A monkeypatched fake must accept exactly what the real function does.

    This exists because it didn't: the fakes below used to take
    `datastack=` / `category=`, which upstream had removed, so production
    code calling `invalidate_server_cache(datastack=...)` raised `TypeError` while the
    tests passed happily against the permissive stand-in.
    """
    import inspect

    assert (
        list(inspect.signature(fake).parameters)
        == list(inspect.signature(real).parameters)
    ), (
        f"fake signature {inspect.signature(fake)} does not match the real "
        f"{inspect.signature(real)} — a fake that is more permissive than the "
        "real function hides upstream signature changes"
    )


def test_stats_report_that_counters_are_gone_rather_than_faking_zeros():
    """Upstream removed the counter registry with the config rewrite.

    Reporting zeros would be worse than reporting nothing: a graph reading
    `hits: 0` forever looks like a stone-cold cache, which is a specific and
    wrong conclusion. The explicit flag lets a consumer tell "unavailable"
    from "zero".
    """
    stats = cave.server_metadata_cache_stats()
    assert stats["counters_available"] is False
    # `enabled` still answers the question /stats was mainly read for.
    assert stats["enabled"] is False  # the fixture leaves the cache off
