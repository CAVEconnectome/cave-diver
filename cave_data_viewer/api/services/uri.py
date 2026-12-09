"""Shared URI retrieval helpers for deployment-owned content.

The application currently reads small catalogs (feature-table manifests,
dataset recipes) plus larger parquet payloads from the same two backends:

- ``file://`` for local development and mounted deployment config;
- ``gs://`` for content that operators update without rebuilding the app.

Keep the transport here rather than in a feature-specific package so every
catalog uses the same ADC/project behavior and directory-listing semantics.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from .blob_store import GcsBlobStore


class UriReader:
    """Refresh-scoped reader for local and GCS-backed content.

    A catalog refresh commonly performs one list followed by many reads. The
    reader reuses one lazy :class:`GcsBlobStore` per bucket for that unit of
    work, avoiding repeated client/auth initialization without introducing
    process-global clients or cross-request state.
    """

    def __init__(self, *, project: str | None = None) -> None:
        self._project = project
        self._gcs_stores: dict[str, GcsBlobStore] = {}

    def fetch_bytes(self, uri: str) -> bytes:
        """Return the contents of a ``file://`` or ``gs://`` URI."""
        parsed = urlparse(uri)
        scheme = parsed.scheme

        if scheme in ("", "file"):
            path = local_path_for(uri)
            if path is None:  # defensive: both cases above are local
                raise ValueError(f"could not derive local path from {uri!r}")
            return path.read_bytes()

        if scheme == "gs":
            if not parsed.netloc:
                raise ValueError(f"gs:// URI missing bucket: {uri!r}")
            blob_name = parsed.path.lstrip("/")
            if not blob_name:
                raise ValueError(f"gs:// URI missing object path: {uri!r}")
            return self._gcs_store(parsed.netloc).get_bytes(blob_name)

        raise ValueError(f"unsupported URI scheme {scheme!r} in {uri!r}")

    def list_yaml_uris(self, uri: str) -> list[str]:
        """List immediate YAML children under a local or GCS prefix."""
        parsed = urlparse(uri)
        scheme = parsed.scheme

        if scheme in ("", "file"):
            path = local_path_for(uri)
            if path is None or not path.is_dir():
                return []
            return [
                f"file://{child.resolve()}"
                for child in sorted(path.iterdir())
                if child.is_file() and child.suffix.lower() in (".yaml", ".yml")
            ]

        if scheme == "gs":
            if not parsed.netloc:
                raise ValueError(f"gs:// URI missing bucket: {uri!r}")
            prefix = parsed.path.lstrip("/")
            if prefix and not prefix.endswith("/"):
                prefix += "/"
            out: list[str] = []
            for name in self._gcs_store(parsed.netloc).list_names(prefix):
                if name.endswith("/"):
                    continue
                rest = name[len(prefix) :] if prefix else name
                if "/" in rest:
                    continue
                if rest.endswith((".yaml", ".yml")):
                    out.append(f"gs://{parsed.netloc}/{name}")
            return sorted(out)

        raise ValueError(f"unsupported URI scheme {scheme!r} in {uri!r}")

    def _gcs_store(self, bucket_name: str) -> GcsBlobStore:
        store = self._gcs_stores.get(bucket_name)
        if store is None:
            store = GcsBlobStore(bucket_name, project=self._project)
            self._gcs_stores[bucket_name] = store
        return store


def fetch_bytes(
    uri: str,
    *,
    project: str | None = None,
    reader: UriReader | None = None,
) -> bytes:
    """Compatibility wrapper around :meth:`UriReader.fetch_bytes`.

    Pass a shared ``reader`` when several operations belong to one catalog
    refresh. One-off callers can continue passing only ``project``.
    """
    return (reader or UriReader(project=project)).fetch_bytes(uri)


def list_yaml_uris(
    uri: str,
    *,
    project: str | None = None,
    reader: UriReader | None = None,
) -> list[str]:
    """List immediate ``*.yaml``/``*.yml`` children under a URI prefix.

    GCS listing is recursive by default; this helper deliberately returns
    only immediate children so a dataset catalog cannot accidentally ingest
    another nested namespace.
    """
    return (reader or UriReader(project=project)).list_yaml_uris(uri)


def local_path_for(uri: str) -> Path | None:
    """Return a local path for a filesystem URI, otherwise ``None``."""
    parsed = urlparse(uri)
    if parsed.scheme == "":
        return Path(uri)
    if parsed.scheme == "file":
        return Path(parsed.path)
    return None


def uri_stem(uri: str) -> str:
    """Return the filename stem from a local or remote URI."""
    return Path(urlparse(uri).path).stem
