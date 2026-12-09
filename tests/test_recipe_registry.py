"""Tests for `RecipeRegistry` — the shared loader for built-in recipes
and examples.

Two-source layout (repo → env override) mirrors
`services/datastack_config.py`. Tests use a `tmp_path` dir as the repo
source and skip the env-override branch (covered by integration tests).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cave_data_viewer.api.services.recipe_registry import RecipeRegistry
from cave_data_viewer.api.services.swr import SwrCache


@pytest.fixture()
def repo_root(tmp_path: Path) -> Path:
    (tmp_path / "config" / "recipes" / "ds_x").mkdir(parents=True)
    (tmp_path / "config" / "examples" / "ds_x").mkdir(parents=True)
    (tmp_path / "config" / "examples" / "ds_x" / "_assets").mkdir()
    return tmp_path


def _write_yaml(p: Path, content: dict) -> None:
    p.write_text(yaml.safe_dump(content, sort_keys=False))


def _recipe(recipe_id: str, title: str) -> dict:
    return {
        "version": 1,
        "kind": "connectivity",
        "id": recipe_id,
        "title": title,
    }


class _ImmediateRevalidator:
    """Test double with RevalidationExecutor's deduplicating submit shape."""

    def __init__(self) -> None:
        self.keys: list[object] = []
        self.errors: list[Exception] = []

    def submit(self, key, fn) -> bool:
        self.keys.append(key)
        try:
            fn()
        except Exception as exc:  # production executor logs + swallows too
            self.errors.append(exc)
        return True


def test_from_app_reuses_shared_catalog_revalidator(tmp_path: Path) -> None:
    from flask import Flask

    app = Flask(__name__)
    shared = _ImmediateRevalidator()
    app.extensions["dcv_catalog_revalidator"] = shared
    app.config.update(
        CONTENT_BASE_URI=f"file://{tmp_path}/",
        GCS_CACHE_PROJECT=None,
        CACHE_RECIPE_CATALOG_SOFT_TTL_SECONDS=300,
        CACHE_RECIPE_CATALOG_HARD_TTL_SECONDS=3600,
    )

    registry = RecipeRegistry.from_app(app)

    assert registry._revalidator is shared


def test_from_app_fails_fast_when_catalog_revalidator_is_missing(
    tmp_path: Path,
) -> None:
    from flask import Flask

    app = Flask(__name__)
    app.config.update(
        CONTENT_BASE_URI=f"file://{tmp_path}/",
        GCS_CACHE_PROJECT=None,
        CACHE_RECIPE_CATALOG_SOFT_TTL_SECONDS=300,
        CACHE_RECIPE_CATALOG_HARD_TTL_SECONDS=3600,
    )

    with pytest.raises(RuntimeError, match="dcv_catalog_revalidator"):
        RecipeRegistry.from_app(app)


def test_loads_builtin_recipe(repo_root: Path) -> None:
    _write_yaml(
        repo_root / "config" / "recipes" / "ds_x" / "show-soma.yaml",
        {
            "version": 1,
            "kind": "connectivity",
            "id": "show-soma",
            "title": "Show soma",
            "decoration_tables": ["soma_table"],
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    recipes = reg.recipes("ds_x")
    assert len(recipes) == 1
    assert recipes[0]["id"] == "show-soma"
    assert recipes[0]["kind"] == "connectivity"


def test_loads_example_with_pinned_mv(repo_root: Path) -> None:
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "l23p-depth.yaml",
        {
            "version": 1,
            "kind": "explorer",
            "id": "l23p-depth",
            "title": "L2/3 depth gradient",
            "summary": "Quick tour of scatter color binding.",
            "pinned": {"mv": 1078},
            "explorer": {
                "ft": "l23p_features",
                "emb": "umap",
                "selection": ["864691135123456789"],
            },
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    examples = reg.examples("ds_x")
    assert len(examples) == 1
    assert examples[0]["pinned"]["mv"] == 1078


def test_rejects_example_missing_title(
    repo_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "bad.yaml",
        {
            "version": 1,
            "kind": "explorer",
            "id": "bad",
            "summary": "no title",
            "pinned": {"mv": 1078},
            "explorer": {"selection": ["x"]},
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.examples("ds_x") == []
    assert any("title" in r.message for r in caplog.records)


def test_rejects_example_with_explorer_root(repo_root: Path) -> None:
    """pinned.root forbidden when kind=explorer."""
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "bad.yaml",
        {
            "version": 1,
            "kind": "explorer",
            "id": "bad",
            "title": "Bad",
            "summary": "explorer with root",
            "pinned": {"mv": 1078, "root": "864691135123456789"},
            "explorer": {"selection": ["x"]},
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.examples("ds_x") == []


def test_rejects_example_connectivity_missing_root(repo_root: Path) -> None:
    """pinned.root required when kind=connectivity."""
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "bad.yaml",
        {
            "version": 1,
            "kind": "connectivity",
            "id": "bad",
            "title": "Bad",
            "summary": "connectivity without root",
            "pinned": {"mv": 1078},
            "decoration_tables": [],
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.examples("ds_x") == []


def test_filename_must_match_id(repo_root: Path) -> None:
    _write_yaml(
        repo_root / "config" / "recipes" / "ds_x" / "filename-says-foo.yaml",
        {
            "version": 1,
            "kind": "connectivity",
            "id": "body-says-bar",
            "title": "Mismatch",
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.recipes("ds_x") == []


def test_asset_path_resolution(repo_root: Path) -> None:
    asset = repo_root / "config" / "examples" / "ds_x" / "_assets" / "thumb.png"
    asset.write_bytes(b"\x89PNG\r\n\x1a\n")
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.asset_path("ds_x", "thumb.png") == asset
    assert reg.asset_path("ds_x", "missing.png") is None
    # Path traversal must fail at the regex gate, not just at the FS lookup.
    assert reg.asset_path("ds_x", "../../etc/passwd") is None


def test_unknown_datastack_returns_empty(repo_root: Path) -> None:
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.recipes("ds_unknown") == []
    assert reg.examples("ds_unknown") == []


def test_rejects_malformed_yaml(
    repo_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A YAML file that fails to parse should be logged + skipped, not
    raise. The exception handler must catch yaml.YAMLError subclasses."""
    (repo_root / "config" / "recipes" / "ds_x" / "bad-parse.yaml").write_text(
        ": invalid:::yaml{{"
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.recipes("ds_x") == []
    assert any("parse failed" in r.message for r in caplog.records)


def test_rejects_explorer_example_missing_explorer_block(repo_root: Path) -> None:
    """An explorer example must carry an `explorer:` block — otherwise
    there's nothing to load."""
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "bad.yaml",
        {
            "version": 1,
            "kind": "explorer",
            "id": "bad",
            "title": "Bad",
            "summary": "no explorer block",
            "pinned": {"mv": 1078},
            # deliberately no "explorer:" key
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.examples("ds_x") == []


def test_rejects_example_missing_pinned(repo_root: Path) -> None:
    """A `pinned:` block is required on every example regardless of kind."""
    _write_yaml(
        repo_root / "config" / "examples" / "ds_x" / "bad.yaml",
        {
            "version": 1,
            "kind": "connectivity",
            "id": "bad",
            "title": "Bad",
            "summary": "no pinned",
            # no "pinned" key
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.examples("ds_x") == []


def test_rejects_unsupported_version(
    repo_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Examples (and recipes) with a version outside SUPPORTED_SCHEMA_VERSIONS
    are skipped at load time so a future schema can't silently load against
    an older server."""
    _write_yaml(
        repo_root / "config" / "recipes" / "ds_x" / "future.yaml",
        {
            "version": 999,
            "kind": "connectivity",
            "id": "future",
            "title": "From the future",
        },
    )
    reg = RecipeRegistry(repo_root=repo_root)
    assert reg.recipes("ds_x") == []
    assert any("version" in r.message for r in caplog.records)


def test_dataset_catalog_overlays_deployment_recipes(
    repo_root: Path, tmp_path: Path
) -> None:
    _write_yaml(
        repo_root / "config" / "recipes" / "ds_x" / "shared.yaml",
        _recipe("shared", "Deployment title"),
    )
    content_root = tmp_path / "content"
    dataset_dir = content_root / "recipes" / "ds_x"
    dataset_dir.mkdir(parents=True)
    _write_yaml(dataset_dir / "shared.yaml", _recipe("shared", "Dataset title"))
    _write_yaml(
        dataset_dir / "dataset-only.yaml", _recipe("dataset-only", "Dataset only")
    )

    reg = RecipeRegistry(
        repo_root=repo_root,
        dataset_recipes_base_uri=f"file://{content_root}/",
    )

    recipes = reg.recipes("ds_x")
    assert [recipe["id"] for recipe in recipes] == ["shared", "dataset-only"]
    assert recipes[0]["title"] == "Dataset title"


def test_dataset_catalog_is_scoped_by_datastack(
    repo_root: Path, tmp_path: Path
) -> None:
    content_root = tmp_path / "content"
    for ds in ("ds_x", "ds_y"):
        dataset_dir = content_root / "recipes" / ds
        dataset_dir.mkdir(parents=True)
        _write_yaml(dataset_dir / "shared.yaml", _recipe("shared", ds))

    reg = RecipeRegistry(
        repo_root=repo_root,
        dataset_recipes_base_uri=f"file://{content_root}/",
    )

    assert reg.recipes("ds_x")[0]["title"] == "ds_x"
    assert reg.recipes("ds_y")[0]["title"] == "ds_y"


def test_invalid_dataset_recipe_does_not_hide_deployment_recipe(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    _write_yaml(
        repo_root / "config" / "recipes" / "ds_x" / "shared.yaml",
        _recipe("shared", "Deployment title"),
    )
    content_root = tmp_path / "content"
    dataset_dir = content_root / "recipes" / "ds_x"
    dataset_dir.mkdir(parents=True)
    # Filename/id mismatch makes this overlay document invalid.
    _write_yaml(dataset_dir / "shared.yaml", _recipe("wrong-id", "Bad overlay"))

    reg = RecipeRegistry(
        repo_root=repo_root,
        dataset_recipes_base_uri=f"file://{content_root}/",
    )

    assert reg.recipes("ds_x")[0]["title"] == "Deployment title"


def test_dataset_catalog_uses_swr_and_refreshes_stale_entry(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    content_root = tmp_path / "content"
    dataset_dir = content_root / "recipes" / "ds_x"
    dataset_dir.mkdir(parents=True)
    recipe_path = dataset_dir / "shared.yaml"
    _write_yaml(recipe_path, _recipe("shared", "First"))
    cache = SwrCache(soft_ttl=0, hard_ttl=60, maxsize=4)
    revalidator = _ImmediateRevalidator()
    reg = RecipeRegistry(
        repo_root=repo_root,
        dataset_recipes_base_uri=f"file://{content_root}/",
        dataset_cache=cache,
        revalidator=revalidator,
    )

    assert reg.recipes("ds_x")[0]["title"] == "First"
    _write_yaml(recipe_path, _recipe("shared", "Second"))

    # SWR returns the stale value while the revalidator updates the cache.
    assert reg.recipes("ds_x")[0]["title"] == "First"
    assert revalidator.keys == [("dataset_recipes", "ds_x")]
    assert reg.recipes("ds_x")[0]["title"] == "Second"


def test_dataset_catalog_transport_failure_keeps_last_known_good(
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_root = tmp_path / "content"
    dataset_dir = content_root / "recipes" / "ds_x"
    dataset_dir.mkdir(parents=True)
    _write_yaml(dataset_dir / "shared.yaml", _recipe("shared", "Known good"))
    cache = SwrCache(soft_ttl=0, hard_ttl=60, maxsize=4)
    revalidator = _ImmediateRevalidator()
    reg = RecipeRegistry(
        repo_root=repo_root,
        dataset_recipes_base_uri=f"file://{content_root}/",
        dataset_cache=cache,
        revalidator=revalidator,
    )
    assert reg.recipes("ds_x")[0]["title"] == "Known good"

    def _fail(*_args, **_kwargs):
        raise OSError("content store unavailable")

    monkeypatch.setattr(
        "cave_data_viewer.api.services.recipe_registry.list_yaml_uris", _fail
    )
    assert reg.recipes("ds_x")[0]["title"] == "Known good"
    assert revalidator.errors
    assert reg.recipes("ds_x")[0]["title"] == "Known good"
