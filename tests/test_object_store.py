"""Tests for the fail-open cache and strict document storage policies."""

from __future__ import annotations

import logging
import time
from unittest.mock import MagicMock

import pytest

from cave_data_viewer.api.services.blob_store import BlobStoreError, GcsBlobStore
from cave_data_viewer.api.services.l2_codec import get_codec
from cave_data_viewer.api.services.object_store import (
    CacheObjectStore,
    DocumentFormatError,
    DocumentObjectStore,
)


def _mock_transport(
    prefix: str = "cache/",
) -> tuple[GcsBlobStore, MagicMock, MagicMock]:
    mock_client = MagicMock()
    mock_bucket = MagicMock()
    mock_blob = MagicMock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob
    return (
        GcsBlobStore("test-bucket", prefix, client=mock_client),
        mock_bucket,
        mock_blob,
    )


def _build_store_with_mock_client(
    kind: str = "table",
) -> tuple[CacheObjectStore, MagicMock]:
    """Helper: returns `(store, mock_blob)` where the store's lazy
    client is pre-injected as a mock so we can stub blob behavior.
    """
    blobs, _mock_bucket, mock_blob = _mock_transport()
    store = CacheObjectStore("test-bucket", prefix="cache/", kind=kind, blobs=blobs)
    return store, mock_blob


def test_object_name_tuple_key_url_encodes_each_part():
    store = CacheObjectStore("b", prefix="cache/", kind="table")
    name = store._object_name(("ds", 1718, "aibs/cell_info"))
    # Slash inside a tuple element is percent-encoded so it doesn't
    # accidentally introduce a path separator.
    assert name == "cache/ds/1718/aibs%2Fcell_info.parquet"


def test_object_name_string_key_single_segment():
    store = CacheObjectStore("b", prefix="cache/synapse/", kind="synapse")
    name = store._object_name("abc123def456")
    assert name == "cache/synapse/abc123def456.parquet"


def test_object_extension_follows_the_kinds_codec():
    """The extension is the codec's, not a constant: a JSON kind writes
    `.json` and a zip-packaged dataclass writes `.zip`, so an operator
    poking at the bucket can open any object with the obvious tool."""
    for kind, expected in (
        ("table", ".parquet"),
        ("synapse", ".parquet"),
        ("unique_values", ".json"),
        ("column_histograms", ".json"),
        ("cell_id_universe", ".zip"),
        ("spatial_features", ".zip"),
    ):
        store = CacheObjectStore("b", prefix="cache/", kind=kind)
        assert store._object_name("k") == f"cache/k{expected}"


def test_unknown_kind_fails_at_construction():
    """Fail at build time rather than turning every write into a
    swallowed encode error — a store with no codec would silently
    disable L2 for that kind."""
    from cave_data_viewer.api.services.l2_codec import CodecError

    with pytest.raises(CodecError, match="no L2 codec"):
        CacheObjectStore("b", prefix="cache/", kind="not_a_kind")


def test_round_trip_get_returns_value_and_timestamp():
    store, mock_blob = _build_store_with_mock_client()
    # download_as_bytes returns whatever the matching set would have written
    fetched_at = time.time()
    mock_blob.download_as_bytes.return_value = get_codec("table").encode(
        {1: [{"cell_type": "L4"}]}, fetched_at
    )
    result = store.get(("ds", 1, "tbl"))
    assert result is not None
    value, ts = result
    assert value == {1: [{"cell_type": "L4"}]}
    assert abs(ts - fetched_at) < 1e-6


def test_get_on_missing_object_returns_none_and_does_not_warn(caplog):
    """A 404 / NotFound is the routine cold-cache miss; logging it as a
    warning would spam the operational log on every cold pod start.
    """
    store, mock_blob = _build_store_with_mock_client()

    class NotFound(Exception):
        pass

    mock_blob.download_as_bytes.side_effect = NotFound("404 Not Found")
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        result = store.get("missing")
    assert result is None
    assert not caplog.records  # silent on routine 404


def test_get_on_unexpected_error_returns_none_and_warns(caplog):
    """A real outage (auth, timeout) DOES log so ops can spot it."""
    store, mock_blob = _build_store_with_mock_client()
    mock_blob.download_as_bytes.side_effect = TimeoutError("connection timeout")
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        result = store.get("k")
    assert result is None
    assert any("gcs_get_failed" in r.message for r in caplog.records)


def test_set_writes_codec_encoded_bytes_via_upload():
    store, mock_blob = _build_store_with_mock_client()
    store.set(("ds", 1, "tbl"), {1: [{"cell_type": "L4"}]}, fetched_at=12345.0)
    assert mock_blob.upload_from_string.called
    call_args = mock_blob.upload_from_string.call_args
    payload = call_args[0][0]  # first positional
    assert payload[:4] == b"PAR1"  # real parquet, not a pickle
    value, ts = get_codec("table").decode(payload)
    assert value == {1: [{"cell_type": "L4"}]}
    assert ts == 12345.0
    # Content-type comes from the codec, so the object is self-describing
    # in the bucket listing.
    assert call_args.kwargs.get("content_type") == "application/vnd.apache.parquet"


def test_set_swallows_encode_errors(caplog):
    """A value the codec can't represent must not propagate — the L1
    path already succeeded for the user, and nothing was written."""
    store, mock_blob = _build_store_with_mock_client(kind="synapse")
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        store.set("k", {"not": "a frame"}, fetched_at=1.0)  # must not raise
    assert not mock_blob.upload_from_string.called
    assert any("gcs_set_encode_failed" in r.message for r in caplog.records)


def test_get_swallows_decode_errors(caplog):
    """Garbage (or a prior-format object) in the bucket is a miss."""
    store, mock_blob = _build_store_with_mock_client()
    mock_blob.download_as_bytes.return_value = b"not a parquet file"
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        assert store.get("k") is None
    assert any("gcs_get_decode_failed" in r.message for r in caplog.records)


def test_set_swallows_errors(caplog):
    """A failed L2 write must not propagate — the L1 path already
    succeeded for the user, and the next pod that needs the value will
    fall back to CAVE on its own.
    """
    store, mock_blob = _build_store_with_mock_client()
    mock_blob.upload_from_string.side_effect = RuntimeError("503")
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        store.set("k", {1: [{"c": "v"}]}, fetched_at=time.time())  # must not raise
    assert any("gcs_set_failed" in r.message for r in caplog.records)


def test_document_missing_read_returns_none():
    blobs, _mock_bucket, mock_blob = _mock_transport(prefix="userdata/")

    class NotFound(Exception):
        pass

    mock_blob.download_as_bytes.side_effect = NotFound("404 Not Found")
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)
    assert store.get_yaml("1/ds/missing.yaml") is None


def test_document_read_transport_failure_raises():
    blobs, _mock_bucket, mock_blob = _mock_transport(prefix="userdata/")
    mock_blob.download_as_bytes.side_effect = TimeoutError("connection timeout")
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)

    with pytest.raises(BlobStoreError, match="Unable to read"):
        store.get_yaml("1/ds/recipe.yaml")


def test_document_malformed_content_raises_decode_error():
    blobs, _mock_bucket, mock_blob = _mock_transport(prefix="userdata/")
    mock_blob.download_as_bytes.return_value = b"[unterminated"
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)

    with pytest.raises(DocumentFormatError, match="Unable to decode YAML"):
        store.get_yaml("1/ds/recipe.yaml")


def test_document_write_failure_raises():
    blobs, _mock_bucket, mock_blob = _mock_transport(prefix="userdata/")
    mock_blob.upload_from_string.side_effect = RuntimeError("503 unavailable")
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)

    with pytest.raises(BlobStoreError, match="Unable to write"):
        store.set_yaml("1/ds/recipe.yaml", {"id": "personal-one"})


def test_document_list_failure_raises_instead_of_returning_empty():
    blobs, mock_bucket, _mock_blob = _mock_transport(prefix="userdata/")
    mock_bucket.list_blobs.side_effect = RuntimeError("503 unavailable")
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)

    with pytest.raises(BlobStoreError, match="Unable to list"):
        store.list_yaml("1/ds/")


def test_document_list_skips_malformed_items_but_keeps_valid_items():
    blobs, mock_bucket, mock_blob = _mock_transport(prefix="userdata/")
    first = MagicMock(name="valid")
    first.name = "userdata/1/ds/valid.yaml"
    second = MagicMock(name="invalid")
    second.name = "userdata/1/ds/invalid.yaml"
    mock_bucket.list_blobs.return_value = [first, second]
    mock_blob.download_as_bytes.side_effect = [b"id: personal-one\n", b"["]
    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)

    assert store.list_yaml("1/ds/") == [{"id": "personal-one"}]


def test_document_delete_is_idempotent_only_for_missing_objects():
    blobs, _mock_bucket, mock_blob = _mock_transport(prefix="userdata/")

    class NotFound(Exception):
        pass

    store = DocumentObjectStore("test-bucket", "userdata/", blobs=blobs)
    mock_blob.delete.side_effect = NotFound("404 Not Found")
    store.delete("1/ds/missing.yaml")

    mock_blob.delete.side_effect = RuntimeError("permission denied")
    with pytest.raises(BlobStoreError, match="Unable to delete"):
        store.delete("1/ds/recipe.yaml")


def test_build_l2_stores_returns_empty_when_unconfigured():
    from cave_data_viewer.api.services.object_store import build_l2_stores

    class App:
        config = {}

    assert build_l2_stores(App()) == {}


def test_build_l2_stores_populates_all_kinds_per_retention_class():
    """Returns a 2-level dict: outer keys = retention classes, inner keys
    = decoration / synapse kinds. Each prefix is
    `<base><retention>/<kind>/<version>/`."""
    from cave_data_viewer.api.services.object_store import (
        _CACHE_VERSIONS,
        build_l2_stores,
    )

    class App:
        config = {"GCS_CACHE_BUCKET": "my-bucket", "GCS_CACHE_PREFIX": "cdv/"}

    stores = build_l2_stores(App())
    assert set(stores.keys()) == {"default", "longlived"}
    # Inner-key set tracks `_KINDS` in object_store.py — import it to avoid
    # restating the list and going stale every time a new cache kind lands.
    from cave_data_viewer.api.services.object_store import _KINDS

    expected_kinds = set(_KINDS)
    for retention in ("default", "longlived"):
        assert set(stores[retention].keys()) == expected_kinds
        assert all(
            isinstance(store, CacheObjectStore) for store in stores[retention].values()
        )
    assert (
        stores["default"]["table"]._prefix
        == f"cdv/default/table/{_CACHE_VERSIONS['table']}/"
    )
    assert (
        stores["longlived"]["synapse"]._prefix
        == f"cdv/longlived/synapse/{_CACHE_VERSIONS['synapse']}/"
    )


def test_build_l2_stores_normalizes_missing_trailing_slash():
    """An operator who sets `CDV_GCS_CACHE_PREFIX=foo` (no slash) gets
    `foo/<retention>/table/<version>/`, not
    `foo<retention>/table/<version>/`. Cheap defensive normalization."""
    from cave_data_viewer.api.services.object_store import (
        _CACHE_VERSIONS,
        build_l2_stores,
    )

    class App:
        config = {"GCS_CACHE_BUCKET": "b", "GCS_CACHE_PREFIX": "foo"}

    stores = build_l2_stores(App())
    version = _CACHE_VERSIONS["table"]
    assert stores["default"]["table"]._prefix == f"foo/default/table/{version}/"
    assert stores["longlived"]["table"]._prefix == f"foo/longlived/table/{version}/"


def test_build_l2_stores_includes_version_segment_per_kind():
    """Every store's prefix carries a `/<kind>/<version>/` segment sourced
    from `_CACHE_VERSIONS`. Bumping the version routes new writes to a
    fresh subtree without colliding with prior entries.
    """
    from cave_data_viewer.api.services.object_store import (
        _CACHE_VERSIONS,
        build_l2_stores,
    )

    class App:
        config = {"GCS_CACHE_BUCKET": "b", "GCS_CACHE_PREFIX": "cache/"}

    stores = build_l2_stores(App())
    for retention, by_kind in stores.items():
        for kind, store in by_kind.items():
            expected_version = _CACHE_VERSIONS[kind]
            assert f"/{kind}/{expected_version}/" in store._prefix, (
                f"store for retention={retention!r} kind={kind!r} has "
                f"prefix {store._prefix!r}; expected segment "
                f"/{kind}/{expected_version}/"
            )


def test_build_l2_stores_raises_when_kinds_and_versions_diverge(monkeypatch):
    """A new kind added to `_KINDS` without a matching `_CACHE_VERSIONS`
    entry must fail the build, not silently produce an unversioned
    store. Same in reverse — a version entry for a non-existent kind
    is also a configuration bug."""
    from cave_data_viewer.api.services import object_store

    class App:
        config = {"GCS_CACHE_BUCKET": "b"}

    # Add a phantom kind without a version entry.
    monkeypatch.setattr(
        object_store,
        "_KINDS",
        (*object_store._KINDS, "phantom_kind"),
    )
    with pytest.raises(RuntimeError, match="phantom_kind"):
        object_store.build_l2_stores(App())


def test_build_l2_stores_threads_project_into_each_store():
    """`CDV_GCS_CACHE_PROJECT` flows into every store's constructor —
    end-user ADC needs an explicit project for the billing/quota field."""
    from cave_data_viewer.api.services.object_store import build_l2_stores

    class App:
        config = {
            "GCS_CACHE_BUCKET": "b",
            "GCS_CACHE_PREFIX": "cache/",
            "GCS_CACHE_PROJECT": "my-project",
        }

    stores = build_l2_stores(App())
    for retention_kinds in stores.values():
        for store in retention_kinds.values():
            assert store._project == "my-project"


def test_build_l2_stores_project_optional():
    """When `GCS_CACHE_PROJECT` is unset, every store carries `project=None`
    and the Client falls back to whatever the ADC identity provides."""
    from cave_data_viewer.api.services.object_store import build_l2_stores

    class App:
        config = {"GCS_CACHE_BUCKET": "b"}

    stores = build_l2_stores(App())
    for retention_kinds in stores.values():
        for store in retention_kinds.values():
            assert store._project is None


def test_build_info_store_returns_separate_prefix_outside_retention():
    """The marker-file store roots at `<base>info/`, OUTSIDE both the
    `default/` and `longlived/` subtrees so the lifecycle rules' prefix
    scopes never sweep marker files by accident."""
    from cave_data_viewer.api.services.object_store import build_info_store

    class App:
        config = {"GCS_CACHE_BUCKET": "b", "GCS_CACHE_PREFIX": "cache/"}

    info = build_info_store(App())
    assert info is not None
    assert isinstance(info, DocumentObjectStore)
    assert info._prefix == "cache/info/"


def test_build_info_store_returns_none_when_unconfigured():
    from cave_data_viewer.api.services.object_store import build_info_store

    class App:
        config = {}

    assert build_info_store(App()) is None


def test_build_userdata_store_is_a_strict_document_store():
    from cave_data_viewer.api.services.object_store import build_userdata_store

    class App:
        config = {
            "GCS_CACHE_BUCKET": "cache-bucket",
            "GCS_CACHE_PREFIX": "cache/",
            "GCS_USERDATA_BUCKET": "userdata-bucket",
            "GCS_USERDATA_PREFIX": "userdata/",
        }

    userdata = build_userdata_store(App())
    assert isinstance(userdata, DocumentObjectStore)
    assert userdata._bucket_name == "userdata-bucket"
    assert userdata._prefix == "userdata/"


def test_userdata_store_is_never_placed_in_the_cache_bucket():
    """A configured cache bucket alone gives no userdata store: user files
    must not land under the cache's lifecycle rules by default."""
    from cave_data_viewer.api.services.object_store import build_userdata_store

    class App:
        config = {"GCS_CACHE_BUCKET": "cache-bucket", "GCS_CACHE_PREFIX": "cache/"}

    assert build_userdata_store(App()) is None


def test_userdata_prefix_is_normalised_and_may_be_empty():
    from cave_data_viewer.api.services.object_store import build_userdata_store

    class NoSlash:
        config = {"GCS_USERDATA_BUCKET": "u", "GCS_USERDATA_PREFIX": "team-a"}

    class Empty:
        config = {"GCS_USERDATA_BUCKET": "u", "GCS_USERDATA_PREFIX": ""}

    assert build_userdata_store(NoSlash())._prefix == "team-a/"
    assert build_userdata_store(Empty())._prefix == ""
