"""Strict byte-oriented access to objects in Google Cloud Storage.

Higher-level storage policies belong in adapters built on this transport.  In
particular, cache adapters may deliberately turn transport failures into cache
misses, while document adapters should normally let them reach the caller.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, NoReturn

logger = logging.getLogger("cdv.gcs")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("ignoring non-numeric %s=%r; using %s", name, raw, default)
        return default


# Per-call HTTP timeout for GCS. google-cloud-storage defaults to 60s
# already; we pass it explicitly so the value is visible and tunable
# rather than an implicit library default that could shift under us.
DEFAULT_TIMEOUT_SECONDS = _env_float("CDV_GCS_TIMEOUT_SECONDS", 60.0)

# Retry deadline. `DEFAULT_RETRY` retries idempotent operations with
# exponential backoff; left alone its deadline can stack multiple
# minutes onto a request that is already going to fail. Every GCS call
# in this app is a cache read/write or a small document fetch, so a
# 30s ceiling on the whole retry sequence is the right trade: a
# transient 503 still recovers, a sustained outage fails fast enough
# that the L1/CAVE fallback path runs inside the request budget.
_RETRY_DEADLINE_SECONDS = _env_float("CDV_GCS_RETRY_DEADLINE_SECONDS", 30.0)

_retry_lock = threading.Lock()
_retry_cached: Any | None = None


def _bounded_retry() -> Any:
    """`DEFAULT_RETRY` with a bounded deadline, or None if unavailable.

    Resolved lazily (and memoised) so importing this module never pulls
    in the google SDK — GCS is an optional deployment feature.
    """
    global _retry_cached
    if _retry_cached is None:
        with _retry_lock:
            if _retry_cached is None:
                try:
                    from google.cloud.storage.retry import DEFAULT_RETRY

                    _retry_cached = DEFAULT_RETRY.with_deadline(
                        _RETRY_DEADLINE_SECONDS
                    )
                except Exception:  # pragma: no cover - SDK shape drift
                    logger.warning(
                        "google.cloud.storage.retry.DEFAULT_RETRY unavailable; "
                        "falling back to library default retry policy",
                        exc_info=True,
                    )
                    _retry_cached = False
    return None if _retry_cached is False else _retry_cached


def _call_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {"timeout": DEFAULT_TIMEOUT_SECONDS}
    retry = _bounded_retry()
    if retry is not None:
        kwargs["retry"] = retry
    return kwargs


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


# One `storage.Client` per project, shared by every blob store.
#
# Each client authenticates on construction, and the service builds a
# separate store per cache kind (synapse, num_soma, table, spatial features,
# recipes, ...). Constructing one client apiece meant one OAuth token fetch
# apiece: HTTP tracing showed 8 POSTs to `oauth2.googleapis.com/token`
# during a single page load, ~130ms each. The client holds no per-caller
# state — the bucket and object are arguments to every operation — so one
# instance serves all of them, and the credentials it caches are reused.
_shared_clients: dict[Any, Any] = {}
_shared_clients_lock = threading.Lock()


def _shared_storage_client(project) -> Any:
    with _shared_clients_lock:
        client = _shared_clients.get(project)
        if client is None:
            from google.cloud import storage

            client = storage.Client(project=project)
            _shared_clients[project] = client
            logger.info("Initialized shared GCS client (project=%s)", project)
        return client


def reset_shared_storage_clients() -> None:
    """Drop the shared clients; for tests."""
    with _shared_clients_lock:
        _shared_clients.clear()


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
                    self._client = _shared_storage_client(self._project)
        return self._client

    def object_name(self, relative_name: str) -> str:
        return f"{self._prefix}{relative_name}"

    def get_bytes(self, relative_name: str) -> bytes:
        object_name = self.object_name(relative_name)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            return bucket.blob(object_name).download_as_bytes(**_call_kwargs())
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
                **_call_kwargs(),
            )
        except Exception as exc:
            self._raise_error("write", object_name, exc)

    def list_names(self, relative_prefix: str = "") -> list[str]:
        object_prefix = self.object_name(relative_prefix)
        try:
            bucket = self._lazy_client().bucket(self._bucket_name)
            blobs = bucket.list_blobs(prefix=object_prefix, **_call_kwargs())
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
            bucket.blob(object_name).delete(**_call_kwargs())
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
