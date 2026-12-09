"""Schema tests for `DatastackConfig` — focuses on the configurable
cell_id / root_id join-column fields and the bare-string ↔ block-form
coercion that preserves backwards compatibility for pre-existing
deployment YAMLs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cave_data_viewer.api.services.datastack_config import (
    CellIdLookup,
    DatastackConfig,
    RootIdLookupAltTable,
    RootIdLookupTable,
    load_datastack_config,
    require_datastack_config,
    startup_config_report,
)


def test_cell_id_lookup_default_column() -> None:
    """`cell_id_column` defaults to "id" when omitted from the YAML —
    matches every pre-existing deployment's hardcoded behavior.
    """
    lookup = CellIdLookup.model_validate({"kind": "view", "name": "nuc_view"})
    assert lookup.cell_id_column == "id"


def test_cell_id_lookup_explicit_column() -> None:
    lookup = CellIdLookup.model_validate(
        {"kind": "view", "name": "nuc_view", "cell_id_column": "nucleus_id"}
    )
    assert lookup.cell_id_column == "nucleus_id"


def test_main_table_bare_string_coerces() -> None:
    """Pre-existing YAMLs write `root_id_lookup_main_table: <table>` as
    a bare string. After the schema change to `RootIdLookupTable`, the
    `mode="before"` validator coerces it transparently so old YAMLs
    keep parsing without an edit.
    """
    cfg = DatastackConfig.model_validate(
        {"root_id_lookup_main_table": "nucleus_detection_v0"}
    )
    assert isinstance(cfg.root_id_lookup_main_table, RootIdLookupTable)
    assert cfg.root_id_lookup_main_table.name == "nucleus_detection_v0"
    assert cfg.root_id_lookup_main_table.cell_id_column == "id"
    assert cfg.root_id_lookup_main_table.pt_root_column == "pt_root_id"


def test_main_table_block_form_with_overrides() -> None:
    cfg = DatastackConfig.model_validate(
        {
            "root_id_lookup_main_table": {
                "name": "alt_table",
                "cell_id_column": "nucleus_id",
                "pt_root_column": "root_id_native",
            }
        }
    )
    main = cfg.root_id_lookup_main_table
    assert main is not None
    assert main.name == "alt_table"
    assert main.cell_id_column == "nucleus_id"
    assert main.pt_root_column == "root_id_native"


def test_alt_tables_bare_string_coerces() -> None:
    cfg = DatastackConfig.model_validate(
        {"root_id_lookup_alt_tables": ["legacy_points", "older_alt"]}
    )
    alts = cfg.root_id_lookup_alt_tables
    assert len(alts) == 2
    assert all(isinstance(a, RootIdLookupAltTable) for a in alts)
    assert alts[0].name == "legacy_points"
    # Alt-table defaults match the historical hardcoded rename
    # (`target_id` payload, filtered by `pt_ref_root_id`).
    assert alts[0].cell_id_column == "target_id"
    assert alts[0].pt_root_column == "pt_ref_root_id"


def test_alt_tables_mixed_list_parses() -> None:
    """A YAML list mixing bare-string and block-form entries — common
    transitional state when promoting one entry to a custom-column
    schema while leaving siblings as-is.
    """
    cfg = DatastackConfig.model_validate(
        {
            "root_id_lookup_alt_tables": [
                "legacy_points",
                {
                    "name": "new_alt",
                    "cell_id_column": "alt_target",
                    "pt_root_column": "alt_root",
                },
            ]
        }
    )
    alts = cfg.root_id_lookup_alt_tables
    assert alts[0].name == "legacy_points"
    assert alts[0].cell_id_column == "target_id"  # defaulted
    assert alts[1].name == "new_alt"
    assert alts[1].cell_id_column == "alt_target"
    assert alts[1].pt_root_column == "alt_root"


def test_main_table_absent_yields_none() -> None:
    """Omitting the field entirely leaves it as None — datastacks
    without a reverse lookup (the SPA hides the cell-id input) are
    represented by absence, not by an empty block.
    """
    cfg = DatastackConfig.model_validate({})
    assert cfg.root_id_lookup_main_table is None
    assert cfg.root_id_lookup_alt_tables == []


def test_cell_id_lookup_resource_includes_column() -> None:
    """`cell_id_lookup_resource()` returns `(name, kind, cell_id_column)`
    — three elements, not two. The resolver uses the third to drive
    both the filter and the dataframe-index column.
    """
    cfg = DatastackConfig.model_validate(
        {
            "cell_id_lookup": {
                "kind": "view",
                "name": "nuc_lookup",
                "cell_id_column": "nucleus_id",
            }
        }
    )
    resolved = cfg.cell_id_lookup_resource()
    assert resolved == ("nuc_lookup", "view", "nucleus_id")


def test_cell_id_lookup_resource_none_when_unset() -> None:
    cfg = DatastackConfig.model_validate({})
    assert cfg.cell_id_lookup_resource() is None


# --- override layering -------------------------------------------------------
#
# `load_datastack_config` reads every directory `datastack_config_dirs()`
# reports and DEEP-MERGES the YAML documents in path order before
# validating once. The bug these tests lock out: the loader used to
# rebind `cfg = DatastackConfig.model_validate(data)` per file, so a
# deployment override that set a single key silently discarded every
# field the base YAML declared — while the docstring promised layering.


def _write_yaml(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False))


@pytest.fixture()
def layered_app(tmp_path, monkeypatch):
    """App whose repo-root config dir and override dir are both under
    `tmp_path`, so the two-layer merge can be exercised in isolation from
    whatever the checkout actually ships."""
    from cave_data_viewer.api import create_app
    from cave_data_viewer.api.services import datastack_config as dc

    base_dir = tmp_path / "base" / "datastacks"
    base_dir.mkdir(parents=True)
    override_dir = tmp_path / "override" / "datastacks"
    override_dir.mkdir(parents=True)

    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", tmp_path / "base")
    app = create_app()
    app.config["DATASTACK_CONFIG_DIR"] = str(override_dir)
    app.config["ALIGNED_VOLUME_CONFIG_DIR"] = str(tmp_path / "override" / "aligned_volumes")
    return app, base_dir, override_dir


def test_override_preserves_base_fields(layered_app) -> None:
    app, base_dir, override_dir = layered_app
    _write_yaml(
        base_dir / "ds.yaml",
        {
            "live_mode": True,
            "cache_alias": "shared",
            "cell_id_lookup": {"kind": "view", "name": "nuc_view"},
        },
    )
    _write_yaml(override_dir / "ds.yaml", {"live_mode": False})

    with app.app_context():
        cfg = load_datastack_config("ds")
    assert cfg.live_mode is False          # overridden
    assert cfg.cache_alias == "shared"     # preserved
    assert cfg.cell_id_lookup is not None
    assert cfg.cell_id_lookup.name == "nuc_view"


def test_override_merges_nested_mappings(layered_app) -> None:
    """A partial `synapse:` override keeps the base's sibling keys —
    the whole point of "overrides layer on top"."""
    app, base_dir, override_dir = layered_app
    _write_yaml(
        base_dir / "ds.yaml",
        {"synapse": {"position_prefix": "ctr_pt", "columns": ["id", "size"]}},
    )
    _write_yaml(
        override_dir / "ds.yaml",
        {"synapse": {"position_prefix": "anchor_pt"}},
    )

    with app.app_context():
        cfg = load_datastack_config("ds")
    assert cfg.synapse is not None
    assert cfg.synapse.position_prefix == "anchor_pt"
    assert cfg.synapse.columns == ["id", "size"]


def test_override_replaces_lists_rather_than_concatenating(layered_app) -> None:
    """Lists are whole values: an override that names `columns` is
    stating the entire projection, not appending to the base's."""
    app, base_dir, override_dir = layered_app
    _write_yaml(
        base_dir / "ds.yaml",
        {"synapse": {"columns": ["id", "pre_pt_root_id", "post_pt_root_id"]}},
    )
    _write_yaml(override_dir / "ds.yaml", {"synapse": {"columns": ["id"]}})

    with app.app_context():
        cfg = load_datastack_config("ds")
    assert cfg.synapse is not None
    assert cfg.synapse.columns == ["id"]


def test_aligned_volume_override_merges_too(tmp_path, monkeypatch) -> None:
    from cave_data_viewer.api import create_app
    from cave_data_viewer.api.services import datastack_config as dc

    base_dir = tmp_path / "base" / "aligned_volumes"
    base_dir.mkdir(parents=True)
    (tmp_path / "base" / "datastacks").mkdir()
    override_dir = tmp_path / "override" / "aligned_volumes"
    override_dir.mkdir(parents=True)

    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", tmp_path / "base")
    app = create_app()
    app.config["ALIGNED_VOLUME_CONFIG_DIR"] = str(override_dir)

    _write_yaml(
        base_dir / "av.yaml",
        {
            "spatial": {"provider": "cortex", "params": {"depth_range": [0, 1000]}},
            "synapse": {"position_prefix": "ctr_pt"},
        },
    )
    _write_yaml(override_dir / "av.yaml", {"synapse": {"position_prefix": "anchor_pt"}})

    with app.app_context():
        cfg = dc.load_aligned_volume_config("av")
    assert cfg.synapse.position_prefix == "anchor_pt"
    assert cfg.spatial.provider == "cortex"


# --- repo-root candidate gating ----------------------------------------------


def test_repo_root_candidate_requires_a_datastacks_subdir(tmp_path, monkeypatch) -> None:
    """`_REPO_ROOT_CONFIG` resolves to `<site-packages>/config` in a wheel
    install — a directory that may belong to some unrelated distribution.
    It only counts as ours when it carries `datastacks/`.
    """
    from cave_data_viewer.api.services import datastack_config as dc

    stray = tmp_path / "config"
    stray.mkdir()
    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", stray)
    assert dc._repo_root_config_dir() is None

    (stray / "datastacks").mkdir()
    assert dc._repo_root_config_dir() == stray


def test_missing_repo_root_is_skipped(tmp_path, monkeypatch) -> None:
    from cave_data_viewer.api.services import datastack_config as dc

    monkeypatch.setattr(dc, "_REPO_ROOT_CONFIG", tmp_path / "nope")
    assert dc._repo_root_config_dir() is None


# --- startup report / require_datastack_config -------------------------------


def test_startup_config_report_mirrors_discovery(layered_app) -> None:
    app, base_dir, override_dir = layered_app
    _write_yaml(base_dir / "ds_a.yaml", {})
    _write_yaml(override_dir / "ds_b.yaml", {})

    with app.app_context():
        report = startup_config_report()
    assert report["datastacks"] == ["ds_a", "ds_b"]
    assert str(base_dir) in report["datastack_dirs"]
    assert str(override_dir) in report["datastack_dirs"]
    assert "aligned_volume_dirs" in report
    assert "aligned_volumes" in report
    assert "feature_tables_base_uri" in report


def test_require_datastack_config_raises_when_empty(layered_app) -> None:
    app, _base_dir, _override_dir = layered_app
    with app.app_context():
        with pytest.raises(RuntimeError) as caught:
            require_datastack_config(allow_empty=False)
    message = str(caught.value)
    # The message has to be actionable: which dirs, and which env var.
    assert "CDV_DATASTACK_CONFIG_DIR" in message
    assert "CDV_ALLOW_EMPTY_CONFIG" in message
    assert "datastacks" in message


def test_require_datastack_config_allows_empty_when_opted_in(layered_app) -> None:
    app, _base_dir, _override_dir = layered_app
    with app.app_context():
        require_datastack_config(allow_empty=True)  # must not raise


def test_require_datastack_config_passes_when_configured(layered_app) -> None:
    app, base_dir, _override_dir = layered_app
    _write_yaml(base_dir / "ds.yaml", {})
    with app.app_context():
        require_datastack_config(allow_empty=False)  # must not raise
