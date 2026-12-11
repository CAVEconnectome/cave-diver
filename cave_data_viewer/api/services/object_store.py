"""Policy adapters over the shared strict GCS byte transport.

``CacheObjectStore`` is deliberately fail-open: reads become cache misses
and writes become no-ops when GCS or serialization fails.
``DocumentObjectStore`` is strict: durable JSON/YAML operations raise on
storage failures so callers cannot accidentally report a successful write
that never happened.

Cache payloads are serialized by the per-kind codecs in
:mod:`.l2_codec` — parquet for the tabular kinds, JSON for the small
dict kinds, a zip of both for the two dataclasses. Deliberately *not*
pickle: the bucket is shared across pods and deploys, so unpickling it
would be arbitrary code execution against bytes no single process owns,
and the pandas pickle payload drifts across library versions.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import quote

import yaml

from .blob_store import BlobNotFoundError, BlobStoreError, GcsBlobStore
from .l2_codec import CODECS, Codec, get_codec

cache_logger = logging.getLogger("cdv.cache.gcs")
document_logger = logging.getLogger("cdv.documents.gcs")
# Bump to INFO so the per-call breadcrumbs (`gcs_*_attempt` / `_ok` / `_miss`)
# are visible in gunicorn logs. Critical for diagnosing SIGILL / SIGKILL
# events where Python `except` can't catch the signal — the last logged
# `_attempt` line names the call that died. Tune down to WARNING once
# the L2 path is stable in production.
cache_logger.setLevel(logging.INFO)


class DocumentFormatError(BlobStoreError):
    """A durable document cannot be encoded or decoded."""


class CacheObjectStore:
    """Fail-open cache keyed by a tuple, list, or string.

    Decoration callers pass tuple keys like `(ds, mat_version, table)`;
    synapse callers pass the SHA1 hex string from `canonical_query_hash`.
    `_object_name` URL-encodes each tuple element so a partner table named
    e.g. `proofreading/status_v1` doesn't blow up the GCS path.

    One store serves exactly one cache `kind`, which picks the codec (see
    :mod:`.l2_codec`) and therefore the object extension and content type.
    `kind` is required rather than defaulted: a wrong-codec store would
    fail every encode and silently disable L2 for that kind, which is
    exactly the kind of quiet degradation the fail-open policy makes hard
    to notice.
    """

    def __init__(
        self,
        bucket_name: str,
        prefix: str = "cache/",
        project: str | None = None,
        *,
        kind: str,
        blobs: GcsBlobStore | None = None,
    ) -> None:
        self._bucket_name = bucket_name
        self._prefix = prefix
        self._project = project
        self._kind = kind
        self._codec: Codec = get_codec(kind)
        self._blobs = blobs or GcsBlobStore(bucket_name, prefix, project)

    def _object_name(self, key: Any) -> str:
        return self._blobs.object_name(self._relative_name(key))

    def _relative_name(self, key: Any) -> str:
        if isinstance(key, (tuple, list)):
            parts = [quote(str(p), safe="") for p in key]
        else:
            parts = [quote(str(key), safe="")]
        return "/".join(parts) + self._codec.extension

    def get(self, key: Any) -> tuple[Any, float] | None:
        """Return `(value, fetched_at)` or None. Never raises.

        Routine cold-cache misses (404 / NotFound) are NOT logged as
        warnings — every cold pod start would otherwise spam the log.
        Other errors (auth, network, bucket missing) DO log so ops can
        spot misconfiguration.

        INFO-level logs bracket each call so a SIGKILL / SIGILL / OOM
        leaves a breadcrumb in the gunicorn log naming the last GCS
        call attempted — Python `except` can't catch process signals.
        """
        obj_name = self._object_name(key)
        cache_logger.info(
            "gcs_get_attempt bucket=%s obj=%s", self._bucket_name, obj_name
        )
        try:
            data = self._blobs.get_bytes(self._relative_name(key))
        except BlobNotFoundError:
            cache_logger.info("gcs_get_miss obj=%s", obj_name)
            return None
        except Exception as exc:
            cache_logger.warning(
                "gcs_get_failed obj=%s: %s: %s",
                obj_name,
                type(exc).__name__,
                exc,
            )
            return None
        try:
            value, fetched_at = self._codec.decode(data)
        except Exception as exc:
            # A decode failure is a miss, never an error: it means the
            # object predates a format change (including the pickle →
            # parquet cutover, whose bytes no codec here will ever
            # accept) or was truncated mid-write. The caller falls back
            # to CAVE and rewrites the entry.
            cache_logger.warning(
                "gcs_get_decode_failed kind=%s obj=%s: %s: %s",
                self._kind,
                obj_name,
                type(exc).__name__,
                exc,
            )
            return None
        cache_logger.info(
            "gcs_get_ok obj=%s bytes=%d age_s=%.1f",
            obj_name,
            len(data),
            time.time() - fetched_at,
        )
        return value, fetched_at

    def set(self, key: Any, value: Any, fetched_at: float) -> None:
        """Encode `(value, fetched_at)` with the kind's codec and write it.
        Swallows all errors."""
        obj_name = self._object_name(key)
        try:
            data = self._codec.encode(value, fetched_at)
        except Exception as exc:
            cache_logger.warning(
                "gcs_set_encode_failed kind=%s obj=%s: %s: %s",
                self._kind,
                obj_name,
                type(exc).__name__,
                exc,
            )
            return
        cache_logger.info(
            "gcs_set_attempt bucket=%s obj=%s bytes=%d",
            self._bucket_name,
            obj_name,
            len(data),
        )
        try:
            self._blobs.put_bytes(
                self._relative_name(key),
                data,
                content_type=self._codec.content_type,
            )
        except Exception as exc:
            cache_logger.warning(
                "gcs_set_failed obj=%s: %s: %s",
                obj_name,
                type(exc).__name__,
                exc,
            )
            return
        cache_logger.info("gcs_set_ok obj=%s bytes=%d", obj_name, len(data))


class DocumentObjectStore:
    """Strict JSON/YAML document storage over GCS.

    Missing reads return ``None`` and deleting an already-missing object is
    idempotent. Every other transport or decoding failure raises.
    """

    def __init__(
        self,
        bucket_name: str,
        prefix: str = "",
        project: str | None = None,
        *,
        blobs: GcsBlobStore | None = None,
    ) -> None:
        self._bucket_name = bucket_name
        self._prefix = prefix
        self._project = project
        self._blobs = blobs or GcsBlobStore(bucket_name, prefix, project)

    def _object_name(self, filename: str) -> str:
        return self._blobs.object_name(filename)

    def get_json(self, filename: str) -> dict | list | None:
        """Read JSON; return ``None`` only when the object is missing."""
        try:
            data = self._blobs.get_bytes(filename)
        except BlobNotFoundError:
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except Exception as exc:
            raise DocumentFormatError(
                f"Unable to decode JSON at {self._object_name(filename)}"
            ) from exc

    def set_json(self, filename: str, value: dict | list) -> None:
        """Write JSON, raising when serialization or storage fails."""
        try:
            data = json.dumps(value, indent=2, sort_keys=True).encode("utf-8")
        except Exception as exc:
            raise DocumentFormatError(
                f"Unable to encode JSON at {self._object_name(filename)}"
            ) from exc
        self._blobs.put_bytes(filename, data, content_type="application/json")

    def get_yaml(self, filename: str) -> dict | list | None:
        """Read YAML; return ``None`` only when the object is missing."""
        try:
            data = self._blobs.get_bytes(filename)
        except BlobNotFoundError:
            return None
        try:
            return yaml.safe_load(data.decode("utf-8"))
        except Exception as exc:
            raise DocumentFormatError(
                f"Unable to decode YAML at {self._object_name(filename)}"
            ) from exc

    def set_yaml(self, filename: str, value: dict | list) -> None:
        """Write YAML, raising when serialization or storage fails."""
        try:
            data = yaml.safe_dump(
                value, sort_keys=False, default_flow_style=False
            ).encode("utf-8")
        except Exception as exc:
            raise DocumentFormatError(
                f"Unable to encode YAML at {self._object_name(filename)}"
            ) from exc
        self._blobs.put_bytes(filename, data, content_type="application/yaml")

    def list_yaml(self, prefix_within_store: str) -> list[dict | list]:
        """List YAML documents, skipping only malformed individual files."""
        out: list[dict | list] = []
        for name in self._blobs.list_names(prefix_within_store):
            if not name.endswith((".yaml", ".yml")):
                continue
            try:
                parsed = self.get_yaml(name)
            except DocumentFormatError as exc:
                document_logger.warning("Skipping malformed document: %s", exc)
                continue
            if parsed is not None:
                out.append(parsed)
        return out

    def delete(self, filename: str) -> None:
        """Delete an object; an already-missing object is still success."""
        try:
            self._blobs.delete(filename)
        except BlobNotFoundError:
            pass


_KINDS: tuple[str, ...] = (
    "num_soma",
    "table",
    "synapse",
    "spatial_features",
    "unique_values",
    # NOTE: embedding frames are intentionally NOT here. Their source is
    # already a static, in-region GCS parquet, so the per-pod L1 cache
    # (`dcv_embedding_frame_cache`, a plain SwrCache) is enough — an L2
    # mirror would be a redundant second bucket copy. See the cache's
    # construction in api/__init__.py.
    # Full materialized cell_id ↔ root_id universe for one
    # (datastack, mat_version). A `CellUniverse` dataclass stored as a
    # zip of three parquet members — two dense columnar int→int maps of
    # ~low-six-digits of pairs plus positions, single-digit MB total. Immutable per (ds, mv)
    # by construction:
    # materializations are frozen, so this cache effectively never
    # expires while the mat_version is current. First-pod-on-a-new-
    # mat_version pays the CAVE round-trip; all subsequent pods +
    # users hit warm.
    "cell_id_universe",
    # Tiny histogram summary of one feature column (bin counts +
    # min/max for numeric; per-value counts for categorical). A
    # hundred-ish bytes per entry; immutable per (ds, ft, column,
    # dec, mv, bins) since the parquet content is pinned by URI and
    # decoration snapshots are pinned by mat_version. Heavily shared:
    # every user opening the Selection Builder on the same column
    # hits the same entry, so the first user warms the cache and the
    # rest read for the cost of a single small GCS object fetch.
    "column_histograms",
)
_RETENTION_CLASSES: tuple[str, ...] = ("default", "longlived")


# Per-kind L2 path version. Lives in the GCS prefix between `<kind>/`
# and the key tuple, so bumping a version routes new writes to a fresh
# subtree and leaves old entries to age out via the bucket lifecycle
# rule. There is NO migration — old prefix simply becomes unreachable
# to the new code, the cold reads fall through to L1-miss → CAVE
# refetch → L2-rewrite under the new prefix, and the bucket lifecycle
# sweeps the orphans.
#
# When to bump a kind's version:
#   - A cached dataclass changes fields (e.g. CachedSpatialFeatures
#     gains/loses/renames an attribute).
#   - The kind's codec in `services/l2_codec.py` changes its on-disk
#     layout (a parquet column renamed, a zip member added/removed, a
#     JSON envelope reshaped).
#   - The fetcher's output shape changes (e.g. a column type changes,
#     a dict key is renamed, a value's dtype shifts).
#   - You realize the cached value's semantics have changed even
#     though the on-disk shape happens to match.
#
# When NOT to bump:
#   - Adding a new column / dict key with backwards-compatible default
#     handling at the reader.
#   - Refactors that don't change the cached value's identity.
#   - A pandas or pyarrow upgrade on its own. The formats here are
#     self-describing and version-stable, which is precisely why they
#     replaced pickle — a library bump no longer invalidates the bucket.
#
# The cross-version canary test in `tests/test_l2_codec.py` is the
# bite-detector: when a structural change breaks a committed fixture,
# the test names the failing kind and tells the developer exactly which
# constant to bump and how to regenerate the fixture. See
# `tests/fixtures/cache/README.md`.
#
# v1 was the pickle era. Every kind moved to v2 with the parquet/JSON
# cutover: the codecs reject pickle bytes outright, so the v1 subtrees
# are simply never read again and the bucket lifecycle rule sweeps them.
#
# The in-memory values of `num_soma` and `table` became columnar objects
# (`services/columnar_lookup.py`) rather than dicts of records. Not a bump:
# the codecs write byte-identical objects for equal values and decode the
# same records (types included) from existing ones —
# `tests/test_columnar_lookup.py` holds both properties. Likewise
# `cell_id_universe`, whose three dicts became `IntKeyLookup` maps:
# `tests/test_cell_universe.py` checks the bytes against a verbatim copy
# of the old dict encoder and decodes the committed v2 fixture.
#
# Invariant: `set(_KINDS) == set(_CACHE_VERSIONS.keys()) ==
# set(l2_codec.CODECS.keys())`. Enforced in `build_l2_stores`.
_CACHE_VERSIONS: dict[str, str] = {
    "num_soma": "v2",
    # v3: decoration snapshots became `{root_id: [record, ...]}` — every row
    # CAVE returned for a root, not just the m:1 survivors — so a table that
    # is not m:1 onto cells can be disclosed instead of silently collapsing
    # to blanks. Both the fetcher's output shape and the codec's on-disk
    # layout changed (wide -> long), which is two of the bump criteria
    # above. The v2 subtree is simply never read again.
    "table": "v3",
    "synapse": "v2",
    "spatial_features": "v2",
    "unique_values": "v2",
    "cell_id_universe": "v2",
    "column_histograms": "v2",
}


def build_l2_stores(app) -> dict[str, dict[str, CacheObjectStore]]:
    """Return a 2-level dict of named GCS stores per (retention_class, kind),
    or ``{}`` if ``GCS_CACHE_BUCKET`` is unset.

    Layout:
    ::

        {
            "default":   {"cell_type": Store, "num_soma": Store, ...},
            "longlived": {"cell_type": Store, "num_soma": Store, ...},
        }

    Each store's prefix is
    ``<GCS_CACHE_PREFIX><retention_class>/<kind>/<version>/``,
    e.g. ``cache/default/cell_type/v2/`` or
    ``cache/longlived/synapse/v2/``. Version segment is per-kind, sourced
    from ``_CACHE_VERSIONS``; bumping a kind's version routes new writes
    to a fresh subtree and leaves the prior subtree to age out via
    bucket lifecycle. Retention class is the **outermost** content
    component (after the configured prefix) so lifecycle rules can
    scope to one class (``matchesPrefix: ["cache/default/"]`` etc.).

    `GCS_CACHE_PROJECT` (when set) flows into every store's `Client`
    constructor as the billing/quota project. Necessary for end-user
    ADC; ignored when not set (the client falls back to whatever the
    auth identity carries).
    """
    # Parity assert: a new kind added to `_KINDS` without a matching
    # `_CACHE_VERSIONS` entry would silently default to no versioning
    # if we let it through. Failing the build at boot is the only safe
    # alternative.
    if set(_KINDS) != set(_CACHE_VERSIONS.keys()):
        missing = set(_KINDS) - set(_CACHE_VERSIONS.keys())
        extra = set(_CACHE_VERSIONS.keys()) - set(_KINDS)
        raise RuntimeError(
            "object_store._KINDS and _CACHE_VERSIONS keys must match. "
            f"Missing from _CACHE_VERSIONS: {sorted(missing)}; "
            f"extra in _CACHE_VERSIONS (not in _KINDS): {sorted(extra)}. "
            "Update _CACHE_VERSIONS in cave_data_viewer/api/services/"
            "object_store.py — see the module docstring for when to "
            "bump vs add."
        )
    # Same parity rule for the serialization registry: a kind without a
    # codec has no way to reach the bucket at all.
    if set(_KINDS) != set(CODECS.keys()):
        missing = set(_KINDS) - set(CODECS.keys())
        extra = set(CODECS.keys()) - set(_KINDS)
        raise RuntimeError(
            "object_store._KINDS and l2_codec.CODECS keys must match. "
            f"Missing from CODECS: {sorted(missing)}; "
            f"extra in CODECS (not in _KINDS): {sorted(extra)}. "
            "Register a codec in cave_data_viewer/api/services/l2_codec.py."
        )
    bucket = app.config.get("GCS_CACHE_BUCKET")
    if not bucket:
        return {}
    prefix = app.config.get("GCS_CACHE_PREFIX") or "cache/"
    if not prefix.endswith("/"):
        prefix = prefix + "/"
    project = app.config.get("GCS_CACHE_PROJECT")
    return {
        retention: {
            kind: CacheObjectStore(
                bucket,
                prefix=f"{prefix}{retention}/{kind}/{_CACHE_VERSIONS[kind]}/",
                project=project,
                kind=kind,
            )
            for kind in _KINDS
        }
        for retention in _RETENTION_CLASSES
    }


def build_info_store(app) -> DocumentObjectStore | None:
    """Build a store rooted at `<prefix>info/` for marker files (longlived-
    versions registry, etc.). Lives outside both retention-class subtrees
    so the lifecycle rules don't sweep it. Returns None when GCS is not
    configured."""
    bucket = app.config.get("GCS_CACHE_BUCKET")
    if not bucket:
        return None
    prefix = app.config.get("GCS_CACHE_PREFIX") or "cache/"
    if not prefix.endswith("/"):
        prefix = prefix + "/"
    project = app.config.get("GCS_CACHE_PROJECT")
    return DocumentObjectStore(bucket, prefix=f"{prefix}info/", project=project)


def build_userdata_store(app) -> DocumentObjectStore | None:
    """Build the store for per-user JSON/YAML state (currently: personal
    recipes — see services/recipes.py).

    It has its own bucket (`CDV_GCS_USERDATA_BUCKET`) rather than a prefix
    inside the cache bucket. The cache bucket is disposable and carries
    delete-after-N-days lifecycle rules; these objects are the only copy of
    something a user made, so they must not share its lifecycle, its
    soft-delete setting or its "safe to wipe" reputation. A separate bucket
    also makes the data portable: copying one user's or one project's
    recipes elsewhere is a plain object copy.

    Returns None when no userdata bucket is configured, whether or not the
    cache bucket is."""
    bucket = app.config.get("GCS_USERDATA_BUCKET")
    if not bucket:
        return None
    prefix = app.config.get("GCS_USERDATA_PREFIX") or ""
    if prefix and not prefix.endswith("/"):
        prefix = prefix + "/"
    project = app.config.get("GCS_CACHE_PROJECT")
    return DocumentObjectStore(bucket, prefix=prefix, project=project)
