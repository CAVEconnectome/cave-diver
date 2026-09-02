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
