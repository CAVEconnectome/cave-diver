"""Tests for the shared local/GCS URI retrieval layer."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cave_data_viewer.api.services import uri
from cave_data_viewer.api.services.blob_store import BlobStoreError


def test_fetch_bytes_uses_shared_gcs_transport(monkeypatch):
    transport = MagicMock()
    transport.get_bytes.return_value = b"payload"
    factory = MagicMock(return_value=transport)
    monkeypatch.setattr(uri, "GcsBlobStore", factory)

    assert (
        uri.fetch_bytes("gs://catalog/recipes/ds/one.yaml", project="p") == b"payload"
    )
    factory.assert_called_once_with("catalog", project="p")
    transport.get_bytes.assert_called_once_with("recipes/ds/one.yaml")


def test_list_yaml_uris_keeps_only_immediate_yaml_children(monkeypatch):
    transport = MagicMock()
    transport.list_names.return_value = [
        "recipes/ds/a.yaml",
        "recipes/ds/b.yml",
        "recipes/ds/notes.txt",
        "recipes/ds/nested/c.yaml",
    ]
    monkeypatch.setattr(uri, "GcsBlobStore", MagicMock(return_value=transport))

    assert uri.list_yaml_uris("gs://catalog/recipes/ds") == [
        "gs://catalog/recipes/ds/a.yaml",
        "gs://catalog/recipes/ds/b.yml",
    ]
    transport.list_names.assert_called_once_with("recipes/ds/")


def test_fetch_bytes_reads_local_file(tmp_path: Path):
    source = tmp_path / "recipe.yaml"
    source.write_bytes(b"id: one\n")

    assert uri.fetch_bytes(f"file://{source}") == b"id: one\n"


def test_reader_reuses_one_transport_per_bucket(monkeypatch):
    first_bucket = MagicMock()
    first_bucket.list_names.return_value = ["recipes/ds/one.yaml"]
    first_bucket.get_bytes.return_value = b"id: one\n"
    second_bucket = MagicMock()
    factory = MagicMock(side_effect=[first_bucket, second_bucket])
    monkeypatch.setattr(uri, "GcsBlobStore", factory)
    reader = uri.UriReader(project="billing-project")

    assert reader.list_yaml_uris("gs://catalog/recipes/ds/") == [
        "gs://catalog/recipes/ds/one.yaml"
    ]
    assert reader.fetch_bytes("gs://catalog/recipes/ds/one.yaml") == b"id: one\n"
    assert reader.fetch_bytes("gs://catalog/recipes/ds/two.yaml") == b"id: one\n"
    reader.fetch_bytes("gs://assets/thumbnails/one.webp")

    assert factory.call_args_list == [
        (("catalog",), {"project": "billing-project"}),
        (("assets",), {"project": "billing-project"}),
    ]
    assert first_bucket.get_bytes.call_count == 2


def test_reader_preserves_strict_transport_failures(monkeypatch):
    transport = MagicMock()
    transport.get_bytes.side_effect = BlobStoreError("GCS unavailable")
    monkeypatch.setattr(uri, "GcsBlobStore", MagicMock(return_value=transport))

    with pytest.raises(BlobStoreError, match="unavailable"):
        uri.UriReader().fetch_bytes("gs://catalog/recipes/ds/one.yaml")
