"""GCS transport bounds.

Every blob call gets an explicit timeout and a retry policy with a
deadline. Without the deadline, `DEFAULT_RETRY`'s backoff can stack
minutes onto a call that is going to fail anyway — inside a request the
user is waiting on, and ahead of the L1/CAVE fallback that would have
answered.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from cave_data_viewer.api.services import blob_store as bs
from cave_data_viewer.api.services.blob_store import GcsBlobStore


@pytest.fixture()
def transport():
    client = MagicMock()
    bucket = MagicMock()
    blob = MagicMock()
    client.bucket.return_value = bucket
    bucket.blob.return_value = blob
    return GcsBlobStore("bucket", "cache/", client=client), bucket, blob


def _assert_bounded(call):
    assert call.kwargs["timeout"] == bs.DEFAULT_TIMEOUT_SECONDS
    retry = call.kwargs["retry"]
    assert retry is not None
    assert retry.timeout == bs._RETRY_DEADLINE_SECONDS


def test_get_bytes_is_bounded(transport):
    store, _bucket, blob = transport
    blob.download_as_bytes.return_value = b"x"
    store.get_bytes("k")
    _assert_bounded(blob.download_as_bytes.call_args)


def test_put_bytes_is_bounded(transport):
    store, _bucket, blob = transport
    store.put_bytes("k", b"x", content_type="application/octet-stream")
    call = blob.upload_from_string.call_args
    _assert_bounded(call)
    # The existing arguments are untouched.
    assert call.args[0] == b"x"
    assert call.kwargs["content_type"] == "application/octet-stream"


def test_delete_is_bounded(transport):
    store, _bucket, blob = transport
    store.delete("k")
    _assert_bounded(blob.delete.call_args)


def test_list_names_is_bounded(transport):
    store, bucket, _blob = transport
    bucket.list_blobs.return_value = []
    store.list_names("")
    call = bucket.list_blobs.call_args
    _assert_bounded(call)
    assert call.kwargs["prefix"] == "cache/"
