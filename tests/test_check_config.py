from __future__ import annotations

from pathlib import Path

import yaml

from cave_data_viewer.tools import check_config


def _write_yaml(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False))


def test_explicit_bundle_validates_runtime_recipe_format(tmp_path: Path) -> None:
    root = tmp_path / "deployment"
    _write_yaml(root / "datastacks" / "ds_x.yaml", {"live_mode": False})
    _write_yaml(root / "aligned_volumes" / "av_x.yaml", {})
    _write_yaml(
        root / "recipes" / "ds_x" / "show-soma.yaml",
        {
            "version": 1,
            "kind": "connectivity",
            "id": "show-soma",
            "title": "Show soma",
            "decoration_tables": ["soma_table"],
        },
    )

    assert check_config.main(["--quiet", "--config-root", str(root)]) == 0


def test_legacy_wrapped_recipe_fails_bundle_validation(
    tmp_path: Path,
    capsys,
) -> None:
    root = tmp_path / "deployment"
    _write_yaml(root / "datastacks" / "ds_x.yaml", {})
    _write_yaml(
        root / "recipes" / "ds_x" / "show-soma.yaml",
        {
            "recipes": [
                {
                    "version": 1,
                    "kind": "connectivity",
                    "id": "show-soma",
                    "title": "Show soma",
                }
            ]
        },
    )

    assert check_config.main(["--quiet", "--config-root", str(root)]) == 1
    assert "rejected by RecipeRegistry" in capsys.readouterr().err


def test_empty_bundle_is_not_a_false_green(tmp_path: Path, capsys) -> None:
    root = tmp_path / "deployment"
    root.mkdir()

    assert check_config.main(["--quiet", "--config-root", str(root)]) == 1
    assert "no datastack YAML" in capsys.readouterr().err


def test_checked_in_deployment_bundles_validate() -> None:
    assert check_config.main(
        [
            "--quiet",
            "--config-root",
            str(check_config.REPO_ROOT / "config_minnie"),
            "--config-root",
            str(check_config.REPO_ROOT / "config_v1dd"),
        ]
    ) == 0


# --- default root discovery --------------------------------------------------
#
# The checker used to default to "config/ plus every config_* directory",
# which the runtime never reads: `CDV_DATASTACK_CONFIG_DIR` points at a
# leaf `datastacks/` directory and nothing globs `config_*`. A green run
# against `config_minnie` therefore said nothing about the deployment.
# Now the default mirrors the runtime, and the example bundles are an
# explicitly-announced fallback.


def test_discovery_prefers_the_repo_config_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CDV_DATASTACK_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CDV_ALIGNED_VOLUME_CONFIG_DIR", raising=False)
    (tmp_path / "config" / "datastacks").mkdir(parents=True)
    (tmp_path / "config_example" / "datastacks").mkdir(parents=True)

    roots = check_config._discover_config_roots(tmp_path)
    assert roots == [(tmp_path / "config").resolve()]


def test_repo_config_without_datastacks_is_not_a_root(tmp_path, monkeypatch) -> None:
    """Matches the runtime's `_repo_root_config_dir` gate: a bare
    `config/` with no `datastacks/` is not ours."""
    monkeypatch.delenv("CDV_DATASTACK_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CDV_ALIGNED_VOLUME_CONFIG_DIR", raising=False)
    (tmp_path / "config").mkdir()

    assert check_config._discover_config_roots(tmp_path) == []


def test_discovery_uses_the_env_override_bundle(tmp_path, monkeypatch) -> None:
    """`CDV_DATASTACK_CONFIG_DIR` names the leaf YAML directory, so the
    bundle root this checker walks is its parent."""
    monkeypatch.delenv("CDV_ALIGNED_VOLUME_CONFIG_DIR", raising=False)
    bundle = tmp_path / "deploy"
    (bundle / "datastacks").mkdir(parents=True)
    monkeypatch.setenv("CDV_DATASTACK_CONFIG_DIR", str(bundle / "datastacks"))

    assert check_config._discover_config_roots(tmp_path) == [bundle.resolve()]


def test_example_bundles_are_an_announced_fallback(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("CDV_DATASTACK_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CDV_ALIGNED_VOLUME_CONFIG_DIR", raising=False)
    (tmp_path / "config_example" / "datastacks").mkdir(parents=True)

    roots = check_config._discover_config_roots(tmp_path)
    assert roots == [tmp_path / "config_example"]
    out = capsys.readouterr().out
    assert "CDV_DATASTACK_CONFIG_DIR" in out
    assert "NOT read" in out
