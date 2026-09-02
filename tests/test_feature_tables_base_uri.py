"""Tests for CDV_FEATURE_TABLES_BASE_URI wiring into app.config."""

from unittest.mock import patch

from cave_data_viewer.api import create_app
from cave_data_viewer.api.services.datastack_config import _REPO_ROOT_CONFIG


def test_base_uri_defaults_to_the_gated_repo_config(monkeypatch):
    """No env var => the repo-root config bundle as a file:// URI, but only
    when the gate accepts it (a `datastacks/` subdirectory present)."""
    monkeypatch.delenv("CDV_FEATURE_TABLES_BASE_URI", raising=False)
    with patch(
        "cave_data_viewer.api.services.datastack_config._repo_root_config_dir",
        return_value=_REPO_ROOT_CONFIG,
    ):
        app = create_app()
    assert app.config["FEATURE_TABLES_BASE_URI"] == f"file://{_REPO_ROOT_CONFIG}/"


def test_base_uri_falls_back_to_the_docker_mount_when_gate_rejects(monkeypatch):
    """A wheel install with no repo-root `config/datastacks/` must not point
    the catalog at whatever stray `config/` sits next to the package. The
    fallback is the Docker bind-mount target, which may not exist yet — an
    absent directory yields an empty catalog, which is the correct
    behavior under the no-bundled-defaults policy."""
    monkeypatch.delenv("CDV_FEATURE_TABLES_BASE_URI", raising=False)
    with patch(
        "cave_data_viewer.api.services.datastack_config._repo_root_config_dir",
        return_value=None,
    ):
        app = create_app()
    assert app.config["FEATURE_TABLES_BASE_URI"] == "file:///app/config/"


def test_base_uri_from_env_overrides_default(monkeypatch):
    """When set, the env var wins verbatim."""
    monkeypatch.setenv("CDV_FEATURE_TABLES_BASE_URI", "gs://my-bucket/")
    app = create_app()
    assert app.config["FEATURE_TABLES_BASE_URI"] == "gs://my-bucket/"


def test_base_uri_normalized_to_trailing_slash(monkeypatch):
    """Trailing slash is added if missing — downstream join code expects it."""
    monkeypatch.setenv("CDV_FEATURE_TABLES_BASE_URI", "gs://my-bucket")
    app = create_app()
    assert app.config["FEATURE_TABLES_BASE_URI"] == "gs://my-bucket/"
