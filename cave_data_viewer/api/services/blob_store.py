"""Strict byte-oriented access to objects in Google Cloud Storage.

Higher-level storage policies belong in adapters built on this transport.  In
particular, cache adapters may deliberately turn transport failures into cache
misses, while document adapters should normally let them reach the caller.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, NoReturn

logger = logging.getLogger("cdv.gcs")


class BlobStoreError(RuntimeError):
    """An object-store operation failed."""


class BlobNotFoundError(BlobStoreError):
    """The requested object does not exist."""


def _is_not_found(exc: Exception) -> bool:
    """Recognize GCS not-found errors without importing its SDK at startup."""

    try:
        from google.api_core.exceptions import NotFound

        if isinstance(exc, NotFound):
            return True
    except ImportError:
        pass

    return exc.__class__.__name__ == "NotFound" or "404" in str(exc)


class GcsBlobStore:
    """A strict, lazily initialized byte transport for one GCS prefix."""

    def __init__(
        self,
        bucket_name: str,
        prefix: str = "",
        project: str | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        self._bucket_name = bucket_name
        self._prefix = prefix
        self._project = project
        self._client = client
        self._client_lock = threading.Lock()

    def _lazy_client(self) -> Any:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    from google.cloud import storage

                    self._client = storage.Client(project=self._project)
                    logger.info(
                        "Initialized GCS client for bucket %s", self._bucket_name
                    )
        return self._client

    def object_name(self, relative_name: str) -> str:
        return f"{self._prefix}{relative_name}"

    def get_bytes(self, relative_name: str) -> bytes:
        object_name = self.object_name(relative_name)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            return bucket.blob(object_name).download_as_bytes()
        except Exception as exc:
            self._raise_error("read", object_name, exc)

    def put_bytes(
        self,
        relative_name: str,
        value: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        object_name = self.object_name(relative_name)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            bucket.blob(object_name).upload_from_string(
                value,
                content_type=content_type,
            )
        except Exception as exc:
            self._raise_error("write", object_name, exc)

    def list_names(self, relative_prefix: str = "") -> list[str]:
        object_prefix = self.object_name(relative_prefix)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            blobs = bucket.list_blobs(prefix=object_prefix)
            return sorted(
                blob.name[len(self._prefix) :]
                for blob in blobs
                if blob.name.startswith(self._prefix)
            )
        except Exception as exc:
            self._raise_error("list", object_prefix, exc)

    def delete(self, relative_name: str) -> None:
        object_name = self.object_name(relative_name)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            bucket.blob(object_name).delete()
        except Exception as exc:
            self._raise_error("delete", object_name, exc)

    def _raise_error(
        self, operation: str, object_name: str, exc: Exception
    ) -> NoReturn:
        location = f"gs://{self._bucket_name}/{object_name}"
        if _is_not_found(exc):
            raise BlobNotFoundError(f"Object not found: {location}") from exc
        logger.warning(
            "gcs_blob_%s_failed location=%s: %s: %s",
            operation,
            location,
            type(exc).__name__,
            exc,
        )
        raise BlobStoreError(f"Unable to {operation} {location}") from exc
