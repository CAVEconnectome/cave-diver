"""Datastack `view` permission is enforced *in this service*, before any
cached content is served.

`@auth_required` proves only that a token maps to a user. The
materialization engine checks `view` on the datastack, but a warm cache hit
never reaches it — so every route that names a datastack must make the
check itself. These tests run with dev-bypass switched off and a fake
middle-auth user, and drive the real middle-auth permission decorator
(only its two network lookups are stubbed).

`test_every_ds_route_is_gated` is the lint-style guard: it walks the URL
map, so a new `<ds>` route that forgets `@datastack_view_required` fails
here rather than in production.
"""

from __future__ import annotations

import time

import flask
import pytest

from cave_data_viewer.api import URL_PREFIX, auth

API = f"{URL_PREFIX}/api/v1"
XHR = {"X-Requested-With": "XMLHttpRequest"}

# datastack -> auth dataset, as the auth server would answer.
DATASETS = {"ds_ok": "dset_ok", "ds_no": "dset_no", "ds_tos": "dset_tos"}

USER = {
    "id": 7,
    "name": "tester",
    # `view` on dset_ok only. dset_tos is granted *once terms are accepted*:
    # present in the ignore-tos map, absent from the effective one.
    "permissions_v2": {"dset_ok": ["view"]},
    "permissions_v2_ignore_tos": {"dset_ok": ["view"], "dset_tos": ["view"]},
    "missing_tos": [
        {"dataset_name": "dset_tos", "tos_id": 3, "tos_name": "Terms"},
    ],
}


@pytest.fixture()
def gated_app(app, monkeypatch):
    """The standard app with the permission path live: bypass off, an
    authenticated fake user on every request, middle-auth's network
    lookups stubbed."""
    import middle_auth_client.decorators as mac

    def _dataset(namespace, table_id, token):
        assert namespace == "datastack"
        try:
            return DATASETS[table_id]
        except KeyError:
            raise RuntimeError("no dataset") from None

    monkeypatch.setattr(auth, "_DEV_BYPASS", False)
    monkeypatch.setattr(auth, "_permission_probe", None)
    monkeypatch.setattr(mac, "dataset_from_table_id", _dataset)
    # The stale-permission retry refetches the user; keep it offline.
    monkeypatch.setattr(mac, "clear_user_cache_maybe", lambda token: None)
    monkeypatch.setattr(mac, "get_user_cache", lambda token: USER)

    @app.before_request
    def _fake_authenticated_user():
        # What bare `@auth_required` leaves on `flask.g` in production.
        flask.g.auth_token = "tok"
        flask.g.auth_user = USER
        flask.g.public_access = lambda: False

    return app


@pytest.fixture()
def gated(gated_app):
    return gated_app.test_client()


def _ds_routes(app):
    """(method, path) for every API route with a `<ds>` URL argument, with
    `ds_no` substituted and dummy values for the other arguments."""
    out = []
    for rule in app.url_map.iter_rules():
        if "ds" not in rule.arguments:
            continue
        values = {}
        for arg in rule.arguments:
            conv = rule._converters[arg].__class__.__name__
            values[arg] = "ds_no" if arg == "ds" else (
                1 if conv == "IntegerConverter" else "x"
            )
        path = rule.build(values)[1]
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            out.append((method, path))
    return out


def test_every_ds_route_is_gated(gated_app, gated):
    routes = _ds_routes(gated_app)
    # Guard the guard: if route discovery breaks, fail rather than pass vacuously.
    assert len(routes) >= 25
    ungated = []
    for method, path in routes:
        resp = gated.open(path, method=method, headers=XHR)
        body = resp.get_json(silent=True) or {}
        if resp.status_code != 403 or body.get("code") != "missing_permission":
            ungated.append((method, path, resp.status_code, body.get("code")))
    assert ungated == []


def test_denial_uses_service_error_shape(gated):
    resp = gated.get(f"{API}/datastacks/ds_no/versions", headers=XHR)
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["code"] == "missing_permission"
    assert body["details"]["datastack"] == "ds_no"
    assert body["details"]["auth_dataset"] == "dset_no"
    assert body["details"]["request_id"]


def test_denied_request_never_reaches_the_handler(gated, monkeypatch):
    """The point of the change: a warm cache must not answer a user without
    `view`. Any touch of the cache layer by a denied request fails the test."""
    from cave_data_viewer.api.endpoints import datastacks

    def _boom():
        raise AssertionError("handler ran for a user without view")

    monkeypatch.setattr(datastacks, "get_table_meta_cache", _boom)
    assert gated.get(f"{API}/datastacks/ds_no/versions", headers=XHR).status_code == 403
    assert gated.get(f"{API}/datastacks/ds_no/tables", headers=XHR).status_code == 403


def test_permitted_user_passes_the_gate(gated, monkeypatch):
    from cave_data_viewer.api.endpoints import datastacks

    reached = []

    def _reached():
        reached.append(True)
        raise RuntimeError("stop here; the handler was entered")

    monkeypatch.setattr(datastacks, "get_table_meta_cache", _reached)
    gated.get(f"{API}/datastacks/ds_ok/versions", headers=XHR)
    assert reached == [True]


def test_unknown_datastack_is_rejected(gated):
    resp = gated.get(f"{API}/datastacks/nope/versions", headers=XHR)
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_table_id"


def test_missing_tos_xhr_gets_accept_url(gated):
    resp = gated.get(f"{API}/datastacks/ds_tos/versions", headers=XHR)
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["code"] == "missing_tos"
    assert body["details"]["tos_form_url"].endswith("/api/v1/tos/3/accept")


def test_missing_tos_browser_navigation_is_redirected(gated):
    resp = gated.get(f"{API}/datastacks/ds_tos/versions")
    assert resp.status_code == 302
    assert "/api/v1/tos/3/accept" in resp.headers["Location"]


def test_datastack_list_is_filtered_to_viewable(gated, monkeypatch):
    from cave_data_viewer.api.endpoints import datastacks

    monkeypatch.setattr(
        datastacks,
        "list_configured_datastacks",
        lambda: ["ds_ok", "ds_no", "ds_tos", "ds_unknown_to_auth"],
    )
    resp = gated.get(f"{API}/datastacks", headers=XHR)
    assert resp.status_code == 200
    # ds_tos stays: accepting terms would grant view, and the gated routes
    # are what surface the accept form.
    assert resp.get_json() == {"datastacks": ["ds_ok", "ds_tos"]}


def test_datastack_list_filter_fails_closed_on_lookup_error(gated, monkeypatch):
    import middle_auth_client.decorators as mac
    from cave_data_viewer.api.endpoints import datastacks

    def _down(namespace, table_id, token):
        raise ConnectionError("auth server unreachable")

    monkeypatch.setattr(mac, "dataset_from_table_id", _down)
    monkeypatch.setattr(datastacks, "list_configured_datastacks", lambda: ["ds_ok"])
    resp = gated.get(f"{API}/datastacks", headers=XHR)
    assert resp.get_json() == {"datastacks": []}


def _mint(app, ds):
    from cave_data_viewer.api.services.decoration import get_decoration_service

    with app.app_context():
        return get_decoration_service().mint_ticket(
            ds=ds,
            mat_version=1,
            soma_table=None,
            served={1: {"t.col": "a"}},
            soma_included=False,
            soma_served_at=None,
            table_served_at={"t": time.time()},
            minted_at=time.time(),
        )


def test_poll_is_gated_on_the_tickets_datastack(gated_app, gated):
    denied = _mint(gated_app, "ds_no")
    resp = gated.get(f"{API}/decorations/poll?ticket={denied}", headers=XHR)
    assert resp.status_code == 403
    assert resp.get_json()["code"] == "missing_permission"

    allowed = _mint(gated_app, "ds_ok")
    resp = gated.get(f"{API}/decorations/poll?ticket={allowed}", headers=XHR)
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "in_flight"


def test_poll_unknown_ticket_is_still_unknown(gated):
    resp = gated.get(f"{API}/decorations/poll?ticket=deadbeef", headers=XHR)
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "unknown"}


def test_examples_list_is_gated_on_query_datastack(gated):
    resp = gated.get(f"{API}/examples?ds=ds_no", headers=XHR)
    assert resp.status_code == 403
    assert resp.get_json()["code"] == "missing_permission"
    assert gated.get(f"{API}/examples?ds=ds_ok", headers=XHR).status_code == 200


def test_routes_without_a_datastack_stay_open_to_any_user(gated):
    assert gated.get(f"{API}/stats", headers=XHR).status_code == 200
    assert gated.get(f"{API}/plots/specs", headers=XHR).status_code == 200


def test_dev_bypass_skips_the_check():
    # Module import state: conftest sets CDV_DEV_AUTH_BYPASS=1.
    assert auth.is_dev_bypass()
    assert auth.require_datastack_view("anything") is None
    assert auth.can_view_datastack("anything") is True
