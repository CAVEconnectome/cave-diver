"""Layered loader for dataset recipes plus deployment-backed examples.

Two parallel deployment directory layouts under `config/`:
- `config/recipes/<datastack>/<id>.yaml` — built-in recipes (the older
  inline `recipes:` block in `config/datastacks/<ds>.yaml` moved here).
- `config/examples/<datastack>/<id>.yaml` — operator examples, with the
  additional `title` + `summary` (required), `full_text` + `thumbnail`
  (optional), and `pinned: {mv, root?}` (kind-dependent) fields.

Deployment loading matches `services/datastack_config.py`:
  1. Repo-relative `config/` (dev server / Docker bind-mount target)
  2. `CDV_RECIPES_CONFIG_DIR` / `CDV_EXAMPLES_CONFIG_DIR` (env override,
     last-wins — used for ConfigMap injection in helm/k8s deployments)

Recipes have one additional, dataset-scoped content layer:

3. ``<CDV_CONTENT_BASE_URI>/recipes/<datastack>/*.yaml``. This URI-backed
   overlay is SWR-cached per datastack. A recipe with the same id replaces
   the deployment recipe; new ids append to the catalog. Personal recipes
   remain a separate, user-scoped layer owned by ``services/recipes.py`` and
   combined by the SPA.

Deployment files are built once at app boot. Dataset content refreshes
without a pod restart.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from .recipes import SUPPORTED_SCHEMA_VERSIONS
from .revalidation import Revalidator
from .swr import SwrCache
from .uri import UriReader, fetch_bytes, list_yaml_uris, uri_stem

logger = logging.getLogger("cdv.recipe_registry")

# Filename / id allowlist. Matches operator-curated id conventions
# (kebab-case, no leading hyphens, length-bounded).
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")

# Thumbnail basename allowlist — same defense-in-depth pattern as recipe ids,
# plus a closed extension allowlist.
_THUMBNAIL_PATTERN = re.compile(r"^[a-z0-9_-]+\.(png|jpg|webp)$")

# Bounds on prose fields (defense in depth — Pydantic validation in
# datastack_config would also catch these, but the registry is the entry
# point and a malformed example shouldn't even reach Pydantic).
_TITLE_MAX = 200
_SUMMARY_MAX = 500
_FULL_TEXT_MAX = 5000

_VALID_KINDS = frozenset({"connectivity", "explorer", "tables"})


class RecipeRegistry:
    """Deployment registry plus a cached dataset-recipe overlay.

    Constructed at app boot from the repo source and env-override
    sources (last-wins). All datastacks discovered across both sources
    are merged; within a datastack, env-override wins over repo. When a
    dataset content base URI is configured, its per-datastack recipe files
    overlay that deployment result by recipe id.
    """

    def __init__(
        self,
        repo_root: Path | None = None,
        recipes_override_dir: Path | None = None,
        examples_override_dir: Path | None = None,
        dataset_recipes_base_uri: str | None = None,
        gcs_project: str | None = None,
        dataset_cache: SwrCache | None = None,
        revalidator: Revalidator | None = None,
    ) -> None:
        self._recipes: dict[str, list[dict]] = {}
        self._examples: dict[str, list[dict]] = {}
        self._example_assets_roots: dict[str, list[Path]] = {}
        self._dataset_recipes_base_uri = (
            dataset_recipes_base_uri.rstrip("/") + "/"
            if dataset_recipes_base_uri
            else None
        )
        self._gcs_project = gcs_project
        self._dataset_cache = dataset_cache
        self._revalidator = revalidator

        # Repo source (dev server / Docker bind-mount target at /app/config)
        if repo_root is not None:
            self._ingest_dir(
                repo_root / "config" / "recipes", self._recipes, expect_example=False
            )
            self._ingest_dir(
                repo_root / "config" / "examples", self._examples, expect_example=True
            )
            self._register_assets_roots(repo_root / "config" / "examples")

        # Env-override sources (last-wins — replace, not merge, per datastack)
        if recipes_override_dir is not None:
            self._ingest_dir(
                recipes_override_dir, self._recipes, expect_example=False, replace=True
            )
        if examples_override_dir is not None:
            self._ingest_dir(
                examples_override_dir, self._examples, expect_example=True, replace=True
            )
            self._register_assets_roots(examples_override_dir, replace=True)

    @classmethod
    def from_app(cls, app) -> "RecipeRegistry":
        """Build the registry from deployment paths and app configuration.

        The dataset cache is created only when ``CONTENT_BASE_URI`` is
        configured. Background refreshes use the app-owned catalog
        revalidator shared with feature-table manifests.
        """
        cand = Path(__file__).resolve().parents[3]
        repo_root = (
            cand
            if (cand / "config" / "recipes").exists()
            or (cand / "config" / "examples").exists()
            else None
        )
        rec_override = os.environ.get("CDV_RECIPES_CONFIG_DIR")
        ex_override = os.environ.get("CDV_EXAMPLES_CONFIG_DIR")
        content_base = app.config.get("CONTENT_BASE_URI")

        cache = None
        revalidator = None
        if content_base:
            cache = SwrCache(
                soft_ttl=app.config["CACHE_RECIPE_CATALOG_SOFT_TTL_SECONDS"],
                hard_ttl=app.config["CACHE_RECIPE_CATALOG_HARD_TTL_SECONDS"],
                maxsize=64,
            )
            revalidator = app.extensions.get("dcv_catalog_revalidator")
            if revalidator is None:
                raise RuntimeError(
                    "dcv_catalog_revalidator must be initialized before "
                    "RecipeRegistry when CONTENT_BASE_URI is configured"
                )

        return cls(
            repo_root=repo_root,
            recipes_override_dir=Path(rec_override) if rec_override else None,
            examples_override_dir=Path(ex_override) if ex_override else None,
            dataset_recipes_base_uri=content_base,
            gcs_project=app.config.get("GCS_CACHE_PROJECT"),
            dataset_cache=cache,
            revalidator=revalidator,
        )

    # -------- public reads ---------------------------------------------

    def recipes(self, ds: str) -> list[dict]:
        deployment = self._recipes.get(ds, [])
        dataset = self._dataset_recipes(ds)
        if not dataset:
            return list(deployment)

        # Dict insertion order preserves deployment ordering when a dataset
        # recipe replaces an existing id; genuinely new dataset ids append in
        # their deterministic filename order.
        merged = {recipe["id"]: recipe for recipe in deployment}
        merged.update({recipe["id"]: recipe for recipe in dataset})
        return list(merged.values())

    def examples(self, ds: str) -> list[dict]:
        return list(self._examples.get(ds, []))

    def example(self, ds: str, eid: str) -> dict | None:
        for ex in self._examples.get(ds, []):
            if ex.get("id") == eid:
                return ex
        return None

    def asset_path(self, ds: str, filename: str) -> Path | None:
        """Resolve a thumbnail asset path. Returns None if the basename
        fails the allowlist or no source directory has the file."""
        if not _THUMBNAIL_PATTERN.match(filename):
            return None
        for root in self._example_assets_roots.get(ds, []):
            candidate = root / filename
            if candidate.is_file():
                return candidate
        return None

    # -------- ingestion ------------------------------------------------

    def _dataset_recipes(self, ds: str) -> list[dict]:
        """Return the SWR-cached dataset overlay for ``ds``.

        A cold-fetch failure degrades to the deployment catalog. A stale hit
        is served immediately while the shared revalidation primitive updates
        it in the background with per-key stampede protection.
        """
        if self._dataset_recipes_base_uri is None:
            return []

        cache = self._dataset_cache
        key = ("dataset_recipes", ds)
        if cache is None:
            return self._fetch_dataset_recipes_or_fallback(ds)

        hit = cache.get(key)
        if hit is None:
            try:
                value = self._fetch_dataset_recipes(ds)
            except Exception as exc:
                logger.warning(
                    "dataset recipe catalog cold fetch failed ds=%s: %s: %s; "
                    "using deployment recipes",
                    ds,
                    type(exc).__name__,
                    exc,
                )
                return []
            cache.set(key, value)
            return value

        value, freshness = hit
        if freshness == "stale" and self._revalidator is not None:

            def _refresh(_ds=ds, _key=key, _cache=cache) -> None:
                refreshed = self._fetch_dataset_recipes(_ds)
                _cache.set(_key, refreshed)

            self._revalidator.submit(key, _refresh)
        return value

    def _fetch_dataset_recipes_or_fallback(self, ds: str) -> list[dict]:
        try:
            return self._fetch_dataset_recipes(ds)
        except Exception as exc:
            logger.warning(
                "dataset recipe catalog fetch failed ds=%s: %s: %s; "
                "using deployment recipes",
                ds,
                type(exc).__name__,
                exc,
            )
            return []

    def _fetch_dataset_recipes(self, ds: str) -> list[dict]:
        """Fetch and validate ``recipes/<ds>/*.yaml`` from the content URI.

        Transport failures reject the refresh as a unit, preserving the
        last-known-good SWR entry. A malformed individual YAML is a content
        error rather than an outage: it is logged and skipped while valid
        siblings continue to load.
        """
        assert self._dataset_recipes_base_uri is not None
        safe_ds = quote(ds, safe="")
        uri = f"{self._dataset_recipes_base_uri}recipes/{safe_ds}/"
        reader = UriReader(project=self._gcs_project)
        children = list_yaml_uris(uri, reader=reader)
        out: list[dict] = []
        seen: set[str] = set()
        fetch_errors: list[tuple[str, Exception]] = []
        for child in children:
            expected_id = uri_stem(child)
            try:
                body = fetch_bytes(child, reader=reader)
            except Exception as exc:
                fetch_errors.append((child, exc))
                continue
            parsed = self._load_yaml(
                body, expected_id=expected_id, source=child, expect_example=False
            )
            if parsed is None:
                continue
            if parsed["id"] in seen:
                logger.warning(
                    "dataset recipe catalog %s: duplicate id %r in %s; keeping first",
                    uri,
                    parsed["id"],
                    child,
                )
                continue
            seen.add(parsed["id"])
            out.append(parsed)

        if fetch_errors:
            failed = ", ".join(child for child, _exc in fetch_errors)
            raise RuntimeError(f"failed to fetch recipe files: {failed}")
        return out

    def _ingest_dir(
        self,
        root: Path,
        target: dict[str, list[dict]],
        *,
        expect_example: bool,
        replace: bool = False,
    ) -> None:
        if not root.exists():
            return
        for ds_dir in sorted(root.iterdir()):
            if not ds_dir.is_dir():
                continue
            ds = ds_dir.name
            items: list[dict] = []
            for fpath in sorted(ds_dir.glob("*.yaml")):
                parsed = self._load_file(fpath, expect_example=expect_example)
                if parsed is not None:
                    items.append(parsed)
            if replace or ds not in target:
                target[ds] = items
            else:
                target[ds].extend(items)

    def _register_assets_roots(
        self, examples_root: Path, replace: bool = False
    ) -> None:
        if not examples_root.exists():
            return
        for ds_dir in examples_root.iterdir():
            if not ds_dir.is_dir():
                continue
            assets = ds_dir / "_assets"
            if not assets.exists():
                continue
            if replace or ds_dir.name not in self._example_assets_roots:
                self._example_assets_roots[ds_dir.name] = [assets]
            else:
                self._example_assets_roots[ds_dir.name].append(assets)

    def _load_file(self, fpath: Path, *, expect_example: bool) -> dict | None:
        try:
            body = fpath.read_bytes()
        except OSError as exc:
            logger.warning("%s: read failed: %s", fpath, exc)
            return None
        return self._load_yaml(
            body,
            expected_id=fpath.stem,
            source=str(fpath),
            expect_example=expect_example,
        )

    def _load_yaml(
        self,
        body: bytes | str,
        *,
        expected_id: str,
        source: str,
        expect_example: bool,
    ) -> dict | None:
        """Parse and validate one deployment or URI-backed YAML document."""
        try:
            data = yaml.safe_load(body)
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            logger.warning("%s: parse failed: %s", source, exc)
            return None
        if not isinstance(data, dict):
            logger.warning("%s: top-level must be a mapping", source)
            return None

        # Filename must match id.
        if data.get("id") != expected_id:
            logger.warning(
                "%s: id %r doesn't match filename stem", source, data.get("id")
            )
            return None
        if not _ID_PATTERN.match(expected_id):
            logger.warning("%s: filename stem doesn't match id pattern", source)
            return None

        # Version required + supported.
        version = data.get("version")
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            logger.warning(
                "%s: version %r not in supported set %s",
                source,
                version,
                sorted(SUPPORTED_SCHEMA_VERSIONS),
            )
            return None

        # Kind required + allowed.
        kind = data.get("kind")
        if kind not in _VALID_KINDS:
            logger.warning("%s: kind %r not in %s", source, kind, sorted(_VALID_KINDS))
            return None

        if expect_example:
            err = self._validate_example_fields(data, kind)
            if err is not None:
                logger.warning("%s: %s", source, err)
                return None
        else:
            if "pinned" in data:
                logger.warning(
                    "%s: built-in recipes must not carry a `pinned:` block", source
                )
                return None

        return data

    def _validate_example_fields(self, data: dict, kind: str) -> str | None:
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            return "title: required, non-empty string"
        if len(title) > _TITLE_MAX:
            return f"title: too long ({len(title)} > {_TITLE_MAX})"

        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return "summary: required, non-empty string"
        if len(summary) > _SUMMARY_MAX:
            return f"summary: too long ({len(summary)} > {_SUMMARY_MAX})"

        ft = data.get("full_text")
        if ft is not None:
            if not isinstance(ft, str):
                return "full_text: must be a string when present"
            if len(ft) > _FULL_TEXT_MAX:
                return f"full_text: too long ({len(ft)} > {_FULL_TEXT_MAX})"

        thumb = data.get("thumbnail")
        if thumb is not None and (
            not isinstance(thumb, str) or not _THUMBNAIL_PATTERN.match(thumb)
        ):
            return "thumbnail: must match [a-z0-9_-]+\\.(png|jpg|webp)"

        pinned = data.get("pinned")
        if not isinstance(pinned, dict):
            return "pinned: required mapping"
        mv = pinned.get("mv")
        if not isinstance(mv, int) or isinstance(mv, bool):
            return "pinned.mv: required integer"

        if kind == "connectivity":
            root = pinned.get("root")
            if not isinstance(root, str) or not root.strip():
                return "pinned.root: required string for connectivity examples"
        elif kind == "explorer":
            if "root" in pinned:
                return "pinned.root: forbidden for explorer examples"
            explorer = data.get("explorer")
            if not isinstance(explorer, dict):
                return "explorer: required mapping for explorer examples"
            selection = explorer.get("selection")
            if not isinstance(selection, list) or not selection:
                return (
                    "explorer.selection: required non-empty list for explorer examples"
                )
        elif kind == "tables":
            # Explicit arm, not an omission. `kind: tables` is a valid
            # *recipe* kind but not (yet) a valid *example* kind: examples
            # are curated, LTS-pinned entry points and no table-browser
            # example has been designed. Without this branch the generic
            # kind check above would pass and the connectivity-shaped
            # `pinned.root` handling would silently not apply.
            return "kind: tables is not supported for examples"

        return None
