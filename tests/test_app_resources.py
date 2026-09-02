"""Application-level ownership tests for shared infrastructure."""

from pathlib import Path
from unittest.mock import patch

from cave_data_viewer.api import create_app
from cave_data_viewer.api.services.datastack_config import (
    load_aligned_volume_config,
    load_datastack_config,
)
from cave_data_viewer.api.services.lifecycle import shutdown_app_resources
from cave_data_viewer.api.services.object_store import build_l2_stores


def test_l2_store_graph_is_built_once_and_shared_by_all_cache_families():
    with patch("cave_data_viewer.api.build_l2_stores", wraps=build_l2_stores) as build:
        app = create_app({"GCS_CACHE_BUCKET": "test-bucket"})

    build.assert_called_once_with(app)
    stores = app.extensions["dcv_l2_stores"]
    decoration = app.extensions["dcv_decoration"]
    synapse = app.extensions["dcv_synapse_cache"]

    assert decoration.num_soma_mat._l2["default"] is stores["default"]["num_soma"]
    assert (
        decoration.table_decorations_mat._l2["longlived"]
        is stores["longlived"]["table"]
    )
    assert synapse._l2["default"] is stores["default"]["synapse"]


def test_unconfigured_l2_store_graph_is_still_explicitly_owned():
    app = create_app({"GCS_CACHE_BUCKET": None})

    assert app.extensions["dcv_l2_stores"] == {}
    assert app.extensions["dcv_decoration"].num_soma_mat._l2 is None


def test_table_metadata_cache_is_isolated_per_flask_app():
    first = create_app({"CACHE_TABLE_META_TTL_SECONDS": 5})
    second = create_app({"CACHE_TABLE_META_TTL_SECONDS": 500})
    first_cache = first.extensions["dcv_table_meta_cache"]
    second_cache = second.extensions["dcv_table_meta_cache"]

    assert first_cache is not second_cache
    assert first_cache.hard_ttl == 5
    assert second_cache.hard_ttl == 500

    first_cache.set(("versions", "ds"), {"versions": [1]})
    assert second_cache.get(("versions", "ds")) is None


def test_deployment_config_caches_are_isolated_per_flask_app(tmp_path: Path):
    first_ds = tmp_path / "first-datastacks"
    second_ds = tmp_path / "second-datastacks"
    first_av = tmp_path / "first-volumes"
    second_av = tmp_path / "second-volumes"
    for directory in (first_ds, second_ds, first_av, second_av):
        directory.mkdir()
    (first_ds / "shared.yaml").write_text("live_mode: false\n")
    (second_ds / "shared.yaml").write_text("live_mode: true\n")
    (first_av / "volume.yaml").write_text("synapse:\n  position_prefix: first_pt\n")
    (second_av / "volume.yaml").write_text("synapse:\n  position_prefix: second_pt\n")

    first = create_app(
        {
            "DATASTACK_CONFIG_DIR": str(first_ds),
            "ALIGNED_VOLUME_CONFIG_DIR": str(first_av),
        }
    )
    second = create_app(
        {
            "DATASTACK_CONFIG_DIR": str(second_ds),
            "ALIGNED_VOLUME_CONFIG_DIR": str(second_av),
        }
    )

    with first.app_context():
        assert load_datastack_config("shared").live_mode is False
        assert (
            load_aligned_volume_config("volume").synapse.position_prefix == "first_pt"
        )
    with second.app_context():
        assert load_datastack_config("shared").live_mode is True
        assert (
            load_aligned_volume_config("volume").synapse.position_prefix == "second_pt"
        )

    assert (
        first.extensions["dcv_datastack_config_cache"]
        is not second.extensions["dcv_datastack_config_cache"]
    )
    assert (
        first.extensions["dcv_aligned_volume_config_cache"]
        is not second.extensions["dcv_aligned_volume_config_cache"]
    )


def test_shutdown_drains_owned_resources_in_dependency_order():
    calls: list[tuple] = []

    class Warmer:
        def stop(self, *, wait, timeout):
            calls.append(("warmer", wait, timeout))

    class Revalidator:
        def __init__(self, name):
            self.name = name

        def shutdown(self, *, wait):
            calls.append((self.name, wait))

    class Writer:
        def shutdown(self, *, wait, cancel_futures):
            calls.append(("writer", wait, cancel_futures))

    class Decoration:
        warmer = Warmer()
        executor = Revalidator("decoration")

    class App:
        extensions = {
            "dcv_decoration": Decoration(),
            "dcv_catalog_revalidator": Revalidator("catalog"),
            "dcv_l2_writer": Writer(),
        }

    app = App()
    shutdown_app_resources(app, wait=True)
    shutdown_app_resources(app, wait=True)

    assert calls == [
        ("warmer", True, None),
        ("catalog", True),
        ("decoration", True),
        ("writer", True, False),
    ]


def test_shutdown_continues_after_one_resource_fails(caplog):
    calls: list[str] = []

    class BrokenWarmer:
        def stop(self, **_kwargs):
            calls.append("warmer")
            raise RuntimeError("stop failed")

    class Revalidator:
        def shutdown(self, *, wait):
            calls.append(f"revalidator:{wait}")

    class Writer:
        def shutdown(self, *, wait, cancel_futures):
            calls.append(f"writer:{wait}:{cancel_futures}")

    decoration = type(
        "Decoration",
        (),
        {"warmer": BrokenWarmer(), "executor": Revalidator()},
    )()
    app = type(
        "App",
        (),
        {
            "extensions": {
                "dcv_decoration": decoration,
                "dcv_l2_writer": Writer(),
            }
        },
    )()

    shutdown_app_resources(app, wait=False)

    assert calls == ["warmer", "revalidator:False", "writer:False:True"]
    assert "resource=warmer" in caplog.text
