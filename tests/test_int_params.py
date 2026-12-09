"""Integer query params must fail as 422, never 500.

A bare `int(request.args.get(...))` in a route body raises `ValueError`
outside any handler, which lands in the last-resort error handler and is
reported to the caller as an internal error. `?limit=abc` is a caller
mistake and deserves to say so, with a machine-readable
`invalid_<name>` code the SPA can branch on.

Like `test_input_caps.py`, these endpoint tests deliberately do no CAVE
mocking: the parse has to reject before any upstream client is built, so
reaching CAVE at all would fail the test by hanging or erroring
differently.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.endpoints._helpers import (
    int_arg_or_422,
    int_or_422,
    mat_version_arg_or_422,
)
from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services.links import _coerce_partner_ids

ROWS_URL = "/cave-diver/api/v1/datastacks/ds/tables/t/rows"
TABLES_URL = "/cave-diver/api/v1/datastacks/ds/tables"


# --- int_arg_or_422 ----------------------------------------------------------

def _args(app, query: str):
    return app.test_request_context(f"/?{query}")


def test_int_arg_returns_default_when_absent(app):
    with _args(app, "other=1"):
        assert int_arg_or_422("offset", 7) == 7


def test_int_arg_returns_default_when_empty(app):
    """The SPA emits `?offset=` for a cleared input; that means "unset",
    not "the string '' is a number"."""
    with _args(app, "offset="):
        assert int_arg_or_422("offset", 7) == 7


def test_int_arg_parses_a_good_value(app):
    with _args(app, "offset=42"):
        assert int_arg_or_422("offset", 0, minimum=0) == 42


@pytest.mark.parametrize("raw", ["abc", "1.5", "1e3", "0x10", "--3"])
def test_int_arg_rejects_non_integers(app, raw):
    with _args(app, f"offset={raw}"):
        with pytest.raises(ApiError) as caught:
            int_arg_or_422("offset", 0)
    assert caught.value.status == 422
    assert caught.value.code == "invalid_offset"


def test_int_arg_minimum_rejects_rather_than_clamps(app):
    """A negative offset must not be silently raised to 0 — that would
    serve a different page than the caller asked for, with no signal."""
    with _args(app, "offset=-5"):
        with pytest.raises(ApiError) as caught:
            int_arg_or_422("offset", 0, minimum=0)
    assert caught.value.status == 422
    assert caught.value.code == "invalid_offset"


def test_int_arg_maximum_clamps(app):
    """`maximum` is a service-side ceiling, not part of the caller's
    contract, and the endpoints that use it echo the effective value."""
    with _args(app, "limit=999999"):
        assert int_arg_or_422("limit", 100, minimum=1, maximum=1000) == 1000


# --- int_or_422 (JSON body values) -------------------------------------------

def test_int_or_422_accepts_string_and_int():
    assert int_or_422("864691135", "root_id") == 864691135
    assert int_or_422(864691135, "root_id") == 864691135


@pytest.mark.parametrize("raw", ["not-an-id", None, [1], {}])
def test_int_or_422_rejects_garbage(raw):
    with pytest.raises(ApiError) as caught:
        int_or_422(raw, "root_id")
    assert caught.value.status == 422
    assert caught.value.code == "invalid_root_id"


# --- mat_version -------------------------------------------------------------

@pytest.mark.parametrize(
    ("query", "expected"),
    [("", None), ("mat_version=", None), ("mat_version=live", "live"),
     ("mat_version=661", 661)],
)
def test_mat_version_tri_state(app, query, expected):
    with _args(app, query or "x=1"):
        assert mat_version_arg_or_422() == expected


@pytest.mark.parametrize("raw", ["v661", "latest", "6.61"])
def test_mat_version_rejects_garbage(app, raw):
    with _args(app, f"mat_version={raw}"):
        with pytest.raises(ApiError) as caught:
            mat_version_arg_or_422()
    assert caught.value.status == 422
    assert caught.value.code == "invalid_mat_version"


# --- endpoints ---------------------------------------------------------------

@pytest.mark.parametrize("query", ["offset=abc", "offset=-5", "offset=1.5"])
def test_rows_endpoint_rejects_bad_offset(client, query):
    resp = client.get(f"{ROWS_URL}?{query}")
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_offset"


@pytest.mark.parametrize("query", ["limit=abc", "limit=0", "limit=-1"])
def test_rows_endpoint_rejects_bad_limit(client, query):
    resp = client.get(f"{ROWS_URL}?{query}")
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_limit"


def test_tables_endpoint_rejects_bad_mat_version(client):
    resp = client.get(f"{TABLES_URL}?mat_version=v661")
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_mat_version"


# --- partner ids -------------------------------------------------------------

def test_partner_ids_coerce_from_strings():
    assert _coerce_partner_ids(["1", 2, "3"]) == [1, 2, 3]


def test_empty_partner_ids_are_none():
    assert _coerce_partner_ids([]) is None
    assert _coerce_partner_ids(None) is None


@pytest.mark.parametrize("raw", ["abc", None, {}])
def test_partner_ids_reject_non_integers(raw):
    """This used to be `[int(x) for x in ...]` inside a broad
    `except Exception` that reported 502 `link_render_failed` — "CAVE is
    broken" for a malformed request body."""
    with pytest.raises(ApiError) as caught:
        _coerce_partner_ids([1, raw])
    assert caught.value.status == 422
    assert caught.value.code == "invalid_partner_id"
