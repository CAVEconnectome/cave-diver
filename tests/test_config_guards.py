"""Startup-time configuration guards.

These are the checks that turn a silently-insecure deployment into a
loud one: an inherited `AUTH_DISABLED` from another CAVE service's
manifest, an unbounded request body, and a CORS policy that echoes
credentials back to an origin nobody configured.
"""

from __future__ import annotations

import pytest
from flask import Flask

from cave_data_viewer.api import create_app
from cave_data_viewer.api.config import configure_app


def test_auth_disabled_without_dev_bypass_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "true")
    monkeypatch.delenv("CDV_DEV_AUTH_BYPASS", raising=False)

    with pytest.raises(RuntimeError) as caught:
        configure_app(Flask(__name__))

    message = str(caught.value)
    assert "AUTH_DISABLED" in message
    assert "CDV_DEV_AUTH_BYPASS" in message


def test_auth_disabled_is_allowed_alongside_dev_bypass(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "true")
    monkeypatch.setenv("CDV_DEV_AUTH_BYPASS", "1")
    configure_app(Flask(__name__))  # does not raise


def test_auth_disabled_unset_is_fine(monkeypatch):
    monkeypatch.delenv("AUTH_DISABLED", raising=False)
    monkeypatch.delenv("CDV_DEV_AUTH_BYPASS", raising=False)
    configure_app(Flask(__name__))  # does not raise


def test_max_content_length_is_set():
    app = create_app()
    assert app.config["MAX_CONTENT_LENGTH"] == 16 * 1024 * 1024


def test_max_content_length_is_configurable():
    app = create_app({"MAX_CONTENT_LENGTH_BYTES": 4096})
    assert app.config["MAX_CONTENT_LENGTH"] == 4096


def test_oversized_body_is_rejected():
    app = create_app({"MAX_CONTENT_LENGTH_BYTES": 512})
    resp = app.test_client().post(
        "/cave-diver/api/v1/datastacks/ds/cell-ids/lookup",
        data=b"x" * 4096,
        content_type="application/json",
    )
    assert resp.status_code == 413


def test_cors_defaults_to_no_origins_and_no_headers():
    app = create_app()
    assert app.config["CORS_ORIGINS"] == []
    resp = app.test_client().get(
        "/cave-diver/api/v1/healthz", headers={"Origin": "https://evil.example"}
    )
    assert "Access-Control-Allow-Origin" not in resp.headers


def test_cors_is_installed_when_origins_are_configured():
    app = create_app({"CORS_ORIGINS": ["https://ok.example"]})
    resp = app.test_client().get(
        "/cave-diver/api/v1/healthz", headers={"Origin": "https://ok.example"}
    )
    assert resp.headers.get("Access-Control-Allow-Origin") == "https://ok.example"


def test_cave_timeout_defaults():
    app = create_app()
    assert app.config["CAVE_CONNECT_TIMEOUT_SECONDS"] == 10
    assert app.config["CAVE_READ_TIMEOUT_SECONDS"] == 300
    assert app.config["MAX_PARTNERS"] == 20000
