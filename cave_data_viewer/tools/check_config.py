"""Validate deployment configuration bundles and package templates.

By default the checker validates exactly what the *runtime* would read: the
repository's ``config/`` directory when it carries a ``datastacks/``
subdirectory, plus the bundle containing ``CDV_DATASTACK_CONFIG_DIR`` /
``CDV_ALIGNED_VOLUME_CONFIG_DIR`` (those env vars name the leaf YAML
directory, so the bundle root is their parent).  When neither is configured
it falls back to the repository's ``config_*`` example bundles and prints a
note that the runtime does not read them unless pointed at one.

A deployment bundle has the same shape as the directory mounted at
``/app/config``::

    datastacks/*.yaml
    aligned_volumes/*.yaml
    recipes/<datastack>/*.yaml
    examples/<datastack>/*.yaml
    feature_tables/<datastack>/*.{yaml,parquet}

Use repeated ``--config-root`` arguments to validate an explicit set instead.
The command exits non-zero when no datastack configuration is found, unless
``--allow-empty`` is passed.  This prevents a missing/misnamed mount from
turning into a false-green CI result.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import yaml
from pydantic import BaseModel, ValidationError

from cave_data_viewer.api.services.datastack_config import (
    AlignedVolumeConfig,
    DatastackConfig,
    _warn_unknown_fields,
)
from cave_data_viewer.api.services.embeddings.manifest import FeatureTableSpec
from cave_data_viewer.api.services.links import LinkTemplate
from cave_data_viewer.api.services.plots import PlotSpec
from cave_data_viewer.api.services.recipe_registry import RecipeRegistry
from cave_data_viewer.api.services.recipes import recipe_decoration_tables


REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class CheckTarget:
    label: str
    directory: Path
    schema: type[BaseModel]


PACKAGE_TARGETS: tuple[CheckTarget, ...] = (
    CheckTarget("link_template", PACKAGE_ROOT / "api" / "templates" / "links", LinkTemplate),
    CheckTarget("plot_spec", PACKAGE_ROOT / "api" / "templates" / "plots", PlotSpec),
)


def _yaml_files(directory: Path) -> list[Path]:
    """Return the files the deployment loaders actually ingest."""
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.yaml"))


def _check_file(path: Path, schema: type[BaseModel]) -> list[str]:
    """Validate one YAML document against a Pydantic schema."""
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        return [f"{path}: YAML read/parse error: {exc}"]

    if isinstance(data, dict) and "name" not in data and schema in (LinkTemplate, PlotSpec):
        data["name"] = path.stem
    if not isinstance(data, dict):
        return [f"{path}: top-level YAML must be a mapping"]

    _warn_unknown_fields(schema, data, path)
    try:
        schema.model_validate(data)
    except ValidationError as exc:
        return [f"{path}: validation error: {exc}"]
    return []


def _print_result(label: str, path: Path, errors: list[str], *, quiet: bool) -> None:
    if errors:
        for error in errors:
            print(f"[FAIL] {error}", file=sys.stderr)
    elif not quiet:
        print(f"[ ok ] {label}: {path}")


def _check_model_directory(
    target: CheckTarget,
    *,
    quiet: bool,
) -> tuple[list[str], int]:
    files = _yaml_files(target.directory)
    if not target.directory.is_dir():
        if not quiet:
            print(f"[skip] {target.label}: {target.directory} (no directory)")
        return [], 0
    if not files:
        if not quiet:
            print(f"[skip] {target.label}: {target.directory} (no YAMLs)")
        return [], 0

    all_errors: list[str] = []
    for path in files:
        errors = _check_file(path, target.schema)
        all_errors.extend(errors)
        _print_result(target.label, path, errors, quiet=quiet)
    return all_errors, len(files)


def _check_recipe_content(config_root: Path, *, quiet: bool) -> list[str]:
    """Validate recipes/examples through the runtime's actual registry."""
    recipes_root = config_root / "recipes"
    examples_root = config_root / "examples"
    registry = RecipeRegistry(
        recipes_override_dir=recipes_root,
        examples_override_dir=examples_root,
    )
    errors: list[str] = []

    for label, root, getter in (
        ("recipe", recipes_root, registry.recipes),
        ("example", examples_root, registry.examples),
    ):
        if not root.is_dir():
            if not quiet:
                print(f"[skip] {label}: {root} (no directory)")
            continue
        for datastack_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            loaded = {item["id"]: item for item in getter(datastack_dir.name)}
            disallowed = _decoration_disallow(config_root, datastack_dir.name)
            for path in _yaml_files(datastack_dir):
                item = loaded.get(path.stem)
                item_errors: list[str] = []
                if item is None:
                    item_errors.append(
                        f"{path}: rejected by RecipeRegistry (see warning above)"
                    )
                elif blocked := [
                    t for t in recipe_decoration_tables(item) if t in disallowed
                ]:
                    item_errors.append(
                        f"{path}: attaches decoration table(s) on the "
                        f"datastack's decoration_disallow list: {blocked}"
                    )
                elif label == "example" and item.get("thumbnail"):
                    thumbnail = item["thumbnail"]
                    if registry.asset_path(datastack_dir.name, thumbnail) is None:
                        item_errors.append(
                            f"{path}: thumbnail asset {thumbnail!r} does not exist"
                        )
                errors.extend(item_errors)
                _print_result(label, path, item_errors, quiet=quiet)
    return errors


def _decoration_disallow(config_root: Path, datastack: str) -> set[str]:
    """`decoration_disallow` from this bundle's `<datastack>.yaml`.

    This bundle only — the runtime deep-merges every config directory,
    so a list declared in another bundle is not seen here. The implicit
    synapse-table entry comes from CAVE and is not checked offline.
    """
    path = config_root / "datastacks" / f"{datastack}.yaml"
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return set()
    names = data.get("decoration_disallow") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return set()
    return {n for n in names if isinstance(n, str)}


def _local_parquet_path(spec: FeatureTableSpec, yaml_path: Path) -> Path | None:
    uri = spec.source.uri
    if uri is None:
        return yaml_path.with_suffix(".parquet")
    parsed = urlparse(uri)
    if parsed.scheme not in ("", "file"):
        return None
    path = Path(parsed.path if parsed.scheme == "file" else uri)
    return path if path.is_absolute() else REPO_ROOT / path


def _required_feature_columns(spec: FeatureTableSpec) -> set[str]:
    columns = {spec.id_column}
    for values in (
        spec.feature_columns,
        spec.categorical_columns,
        spec.spatial_pre_columns,
        spec.spatial_post_columns,
        spec.depth_columns,
    ):
        columns.update(values or [])
    for category in spec.categories:
        columns.update(category.columns)
    for embedding in spec.embeddings:
        columns.update(embedding.axes)
        if embedding.default_color_by:
            columns.add(embedding.default_color_by)
    if spec.audit:
        if spec.audit.source_root_column:
            columns.add(spec.audit.source_root_column)
        if spec.audit.source_mat_version_column:
            columns.add(spec.audit.source_mat_version_column)
    return columns


def _check_feature_file(path: Path) -> list[str]:
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        return [f"{path}: YAML read/parse error: {exc}"]
    if not isinstance(data, dict):
        return [f"{path}: top-level YAML must be a mapping"]

    if data.get("id") != path.stem:
        return [f"{path}: id {data.get('id')!r} does not match filename stem"]
    if data.get("schema_version", 1) != 1:
        return [f"{path}: unsupported schema_version {data.get('schema_version')!r}"]

    _warn_unknown_fields(FeatureTableSpec, data, path)
    try:
        spec = FeatureTableSpec.model_validate(data)
    except ValidationError as exc:
        return [f"{path}: validation error: {exc}"]

    errors: list[str] = []
    depth_outside_spatial = set(spec.depth_columns) - set(spec.spatial_post_columns)
    if depth_outside_spatial:
        errors.append(
            f"{path}: depth_columns must be a subset of spatial_post_columns; "
            f"unexpected {sorted(depth_outside_spatial)}"
        )

    parquet_path = _local_parquet_path(spec, path)
    if parquet_path is None:
        return errors
    if not parquet_path.is_file():
        errors.append(f"{path}: local parquet does not exist: {parquet_path}")
        return errors

    try:
        frame = pd.read_parquet(parquet_path)
    except Exception as exc:
        errors.append(f"{parquet_path}: parquet read failed: {exc}")
        return errors
    missing = _required_feature_columns(spec) - set(frame.columns)
    if missing:
        errors.append(
            f"{parquet_path}: missing manifest-declared columns {sorted(missing)}"
        )
    return errors


def _check_feature_tables(config_root: Path, *, quiet: bool) -> list[str]:
    root = config_root / "feature_tables"
    if not root.is_dir():
        if not quiet:
            print(f"[skip] feature_table: {root} (no directory)")
        return []
    errors: list[str] = []
    for datastack_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        for path in _yaml_files(datastack_dir):
            item_errors = _check_feature_file(path)
            errors.extend(item_errors)
            _print_result("feature_table", path, item_errors, quiet=quiet)
    return errors


def _runtime_config_roots(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Bundle roots the *runtime* would actually read, in the runtime's
    own precedence order.

    Two sources, matching ``services/datastack_config.py``:

    - ``<repo>/config`` when it exists and carries a ``datastacks/``
      subdirectory (source checkouts, and the Docker ``/app/config``
      bind-mount);
    - the deployment overrides ``CDV_DATASTACK_CONFIG_DIR`` /
      ``CDV_ALIGNED_VOLUME_CONFIG_DIR``. Those env vars point at the
      *leaf* directory holding the YAML files, so the bundle root this
      checker walks is their parent.
    """
    roots: list[Path] = []

    def _add(path: Path) -> None:
        resolved = path.resolve()
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)

    repo_config = repo_root / "config"
    if (repo_config / "datastacks").is_dir():
        _add(repo_config)
    for env_name in ("CDV_DATASTACK_CONFIG_DIR", "CDV_ALIGNED_VOLUME_CONFIG_DIR"):
        raw = os.environ.get(env_name)
        if raw:
            _add(Path(raw).parent)
    return roots


def _discover_config_roots(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Default set of bundle roots to validate.

    Prefers what the runtime would read (:func:`_runtime_config_roots`).
    Only when nothing is configured does it fall back to the repository's
    ``config_*`` example bundles — and it says out loud that the runtime
    will not read those unless pointed at one, so a green run against
    ``config_minnie`` is never mistaken for "the deployment is wired up."
    """
    roots = _runtime_config_roots(repo_root)
    if roots:
        return roots
    fallback = [path for path in sorted(repo_root.glob("config_*")) if path.is_dir()]
    if fallback:
        print(
            "[note] No runtime config root found (no <repo>/config/datastacks, "
            "no CDV_DATASTACK_CONFIG_DIR / CDV_ALIGNED_VOLUME_CONFIG_DIR). "
            "Falling back to the repository's example bundles: "
            f"{', '.join(path.name for path in fallback)}. The runtime will "
            "NOT read these unless CDV_DATASTACK_CONFIG_DIR points at one "
            "(e.g. CDV_DATASTACK_CONFIG_DIR=config_minnie/datastacks)."
        )
    return fallback


def _check_config_root(config_root: Path, *, quiet: bool) -> tuple[list[str], int]:
    if not config_root.is_dir():
        error = f"config root does not exist or is not a directory: {config_root}"
        print(f"[FAIL] {error}", file=sys.stderr)
        return [error], 0
    if not quiet:
        print(f"\nConfig root: {config_root}")

    errors: list[str] = []
    datastack_errors, datastack_count = _check_model_directory(
        CheckTarget("datastack", config_root / "datastacks", DatastackConfig),
        quiet=quiet,
    )
    errors.extend(datastack_errors)
    aligned_errors, _ = _check_model_directory(
        CheckTarget(
            "aligned_volume",
            config_root / "aligned_volumes",
            AlignedVolumeConfig,
        ),
        quiet=quiet,
    )
    errors.extend(aligned_errors)
    errors.extend(_check_recipe_content(config_root, quiet=quiet))
    errors.extend(_check_feature_tables(config_root, quiet=quiet))
    return errors, datastack_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config-root",
        action="append",
        type=Path,
        default=[],
        help=(
            "Deployment bundle to validate. Repeat for multiple deployments. "
            "Defaults to the roots the runtime reads (<repo>/config when it "
            "has a datastacks/ subdirectory, plus the parent of "
            "CDV_DATASTACK_CONFIG_DIR / CDV_ALIGNED_VOLUME_CONFIG_DIR), "
            "falling back to the repository's config_* example bundles."
        ),
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Succeed even when no datastack YAML is present.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Only print warnings and errors.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    roots = [path.resolve() for path in args.config_root] or _discover_config_roots()
    all_errors: list[str] = []
    datastack_count = 0
    for root in roots:
        errors, count = _check_config_root(root, quiet=args.quiet)
        all_errors.extend(errors)
        datastack_count += count

    if datastack_count == 0 and not args.allow_empty:
        error = "no datastack YAML found in any deployment config root"
        all_errors.append(error)
        print(f"[FAIL] {error}", file=sys.stderr)

    for target in PACKAGE_TARGETS:
        errors, _ = _check_model_directory(target, quiet=args.quiet)
        all_errors.extend(errors)

    if all_errors:
        print(f"\n{len(all_errors)} error(s).", file=sys.stderr)
        return 1
    if not args.quiet:
        print("\nAll configuration files validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
