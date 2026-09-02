"""The unhandled-exception handler.

Two regressions this locks down:

1. Registering an `@app.errorhandler(Exception)` stops Flask calling
   `log_exception`, so before this the app served 500s with no traceback
   anywhere. Every 500 must produce a log record.
2. The body used to be `str(err)`, which relays internal detail to any
   caller. Outside dev bypass the client gets a request id and nothing
   else; the id is on the log line so the two can be joined.
"""

from __future__ import annotations

import logging

import pytest
import requests
from flask import Flask

from cave_data_viewer.api.errors import ApiError, register_error_handlers
from cave_data_viewer.api.services import upstream


@pytest.fixture()
def boom_app():
    app = Flask(__name__)
    register_error_handlers(app)

    @app.route("/boom")
    def _boom():
        raise RuntimeError("psql://secret-host:5432 connection string")

    @app.route("/upstream-down")
    def _upstream_down():
        raise requests.exceptions.ConnectionError("connection refused")

    @app.route("/api-error")
    def _api_error():
        raise ApiError(422, "bad_input", "nope", hint="fix it")

    return app


def test_500_body_carries_no_exception_text(boom_app, monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: False)
    resp = boom_app.test_client().get("/boom")

    assert resp.status_code == 500
    body = resp.get_json()
    assert body["code"] == "internal_error"
    assert body["message"] == "Internal server error"
    assert body["details"]["request_id"]
    assert "secret-host" not in resp.get_data(as_text=True)


def test_500_is_logged_with_the_request_id_and_traceback(boom_app, caplog, monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: False)
    with caplog.at_level(logging.ERROR, logger="cdv.errors"):
        resp = boom_app.test_client().get("/boom")

    request_id = resp.get_json()["details"]["request_id"]
    records = [r for r in caplog.records if r.name == "cdv.errors"]
    assert records, "unhandled exception produced no log record"
    record = records[0]
    assert request_id in record.getMessage()
    assert "/boom" in record.getMessage()
    assert "GET" in record.getMessage()
    assert record.exc_info is not None
    assert "secret-host" in record.exc_text


def test_500_echoes_exception_text_under_dev_bypass(boom_app, monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: True)
    resp = boom_app.test_client().get("/boom")
    assert "secret-host" in resp.get_json()["details"]["error"]


def test_unwrapped_transport_failure_becomes_503(boom_app, monkeypatch):
    """A CAVE/GCS call that escaped its try/except still reports the
    outage rather than a generic 500."""
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: False)
    resp = boom_app.test_client().get("/upstream-down")

    assert resp.status_code == 503
    body = resp.get_json()
    assert body["code"] == "upstream_unavailable"
    assert body["details"]["service"] == "cave"
    assert body["details"]["request_id"]


def test_api_error_handler_is_unchanged(boom_app):
    resp = boom_app.test_client().get("/api-error")
    assert resp.status_code == 422
    assert resp.get_json() == {
        "code": "bad_input",
        "message": "nope",
        "hint": "fix it",
        "details": {},
    }


def test_http_exception_handler_is_unchanged(boom_app):
    resp = boom_app.test_client().get("/does-not-exist")
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "http_404"
