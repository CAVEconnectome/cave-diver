"""Parquet → DataFrame loader for feature-table data.

Reads happen once per unique ``parquet_uri`` and cache to
``dcv_embedding_frame_cache`` (immutable ``SwrCache``, L1-only / per-pod).
The parquet content is by-definition unique per URI, so cache hits are
bit-identical to a fresh read — no TTL gating needed. The cache is
deliberately L1-only: the source parquet already lives in a GCS bucket
co-located in-region with the server, so a per-pod parsed-DataFrame
cache is enough — an L2 mirror would just be a redundant second
(re-serialized, usually larger) bucket copy. See ``api/__init__.py``.

The loader does *no* CAVE call. The plan calls for validating that the
parquet's cell_id namespace matches the datastack's
``cell_id_source_table`` (i.e. that cell_ids in the parquet really are rows
of that table), but the universally-correct path is to surface mismatches
at resolver time (cell_id → root_id returns ``status: missing`` for unknown
ids). Active load-time validation can be a future hardening pass; v1 trusts
the manifest.

Multi-dataset note: parquets may carry an optional ``source_ds`` column
that tags each row with the datastack it originates from. When absent
(every single-ds manifest authored before phase 1) the loader fills the
column with the request's ``datastack`` so downstream code sees a
uniformly-tagged frame regardless of whether the parquet itself encodes
the origin. The column is normalized to ``str`` so JSON serialization
and per-row routing don't have to special-case numpy types.
"""

from __future__ import annotations

import io
import logging
import time

import pandas as pd

from .manifest import FeatureTableSpec
from ..uri import fetch_bytes, local_path_for

logger = logging.getLogger(__name__)


def load_feature_table_frame(
    datastack: str,
    ft: FeatureTableSpec,
    *,
    cache_ds: str | None = None,
) -> pd.DataFrame:
    """Return the parquet for ``ft`` as a pandas DataFrame, cached.

    Parameters
    ----------
    datastack
        The datastack this load was made on behalf of. Used only for cache
        key construction; not for any CAVE call.
    ft
        Resolved ``FeatureTableSpec`` from the manifest.
    cache_ds
        Cache-namespace override (defaults to ``datastack``). Lets two
        datastacks that point at the same parquet share cache entries —
        mirrors the ``DatastackConfig.cache_alias`` pattern used by the
        existing immutable caches.

    Notes
    -----
    Cache key shape is ``(cache_ds, feature_table_id, parquet_uri)``. This
    is an L1-only (per-pod) cache — no GCS L2 layer — so the key is just
    an in-process dict tuple, never serialized into a path. There is no
    ``mat_version`` slot: embedding frames are version-independent by
    design (pinned by parquet URI, not by a materialization).
    ``feature_table_id`` is in the key so two tables that happen to share
    a parquet URI (unusual, but possible during dev) don't alias;
    ``parquet_uri`` is the load-bearing slot — content at a URI is
    by-definition fixed, and a repoint to a new file routes to a fresh
    entry.
    """
    from ..cache_accessors import embedding_frame_cache_key, get_embedding_frame_cache
    # `cache_ds` is accepted for callers that already aliased; pass the
    # raw value (or default to `datastack`) to the accessor's key builder,
    # which applies cache_datastack idempotently — passing an already-aliased
    # ds is a no-op since aliases don't self-loop.
    key = embedding_frame_cache_key(cache_ds or datastack, ft.id, ft.source.uri)
    cache_ds = cache_ds or datastack

    def _load() -> pd.DataFrame:
        df = _read_parquet(ft.source.uri)
        _validate_frame(df, ft)
        return _ensure_source_ds(df, datastack)

    cache = get_embedding_frame_cache()
    if cache is None:
        return _load()

    # Single-flighted: parsing a ~500MB parquet is both slow and a memory
    # spike, so N concurrent cold requests must not each hold their own
    # copy of the frame mid-parse.
    t0 = time.perf_counter()
    value, layer = cache.get_or_fetch_with_layer(key, _load)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    logger.debug(
        "feature_table_frame %s ds=%s ft=%s in %.1fms",
        layer, cache_ds, ft.id, elapsed_ms,
    )
    return value


SOURCE_DS_COLUMN: str = "source_ds"
"""Canonical name for the per-row datastack-tag column.

Parquets may already carry this column (multi-ds manifests); when absent
the loader synthesizes it from the request's datastack so every consumer
reads a uniformly-tagged frame.
"""


def _ensure_source_ds(df: pd.DataFrame, default_ds: str) -> pd.DataFrame:
    """Return ``df`` with a ``source_ds`` string column populated.

    Existing column is left in place (multi-ds parquets) but coerced to
    ``str`` so downstream JSON serialization doesn't trip on bytes /
    numpy types. Missing column is filled with ``default_ds`` — the
    single-ds case that every v2 manifest hits.
    """
    if SOURCE_DS_COLUMN in df.columns:
        df = df.copy()
        df[SOURCE_DS_COLUMN] = df[SOURCE_DS_COLUMN].astype(str)
        return df
    df = df.copy()
    df[SOURCE_DS_COLUMN] = default_ds
    return df


def _read_parquet(uri: str) -> pd.DataFrame:
    """Materialize a parquet URI as a DataFrame.

    Local file:// URIs go straight to pyarrow so the parquet can be
    memory-mapped — meaningful for ~500MB frames. Remote URIs fetch into
    memory and feed through ``io.BytesIO``.
    """
    local = local_path_for(uri)
    if local is not None:
        return pd.read_parquet(local)
    body = fetch_bytes(uri)
    return pd.read_parquet(io.BytesIO(body))


def _validate_frame(df: pd.DataFrame, ft: FeatureTableSpec) -> None:
    """Verify the parquet has the columns the manifest claims.

    Missing ``id_column`` is fatal — without it the table can't be
    keyed. Missing entries in ``feature_columns`` / ``categorical_columns``
    / ``depth_columns`` are downgraded to warnings; downstream paths
    handle column absence gracefully and one mistyped column name in
    the manifest shouldn't break the whole table.

    Embedding axes are validated lazily — they're checked when the
    embedding is actually rendered, not at table load time. The same
    parquet can host multiple embeddings, and a typo'd axis on one
    shouldn't take down the others.
    """
    if ft.id_column not in df.columns:
        raise ValueError(
            f"parquet at {ft.source.uri!r}: missing required id_column "
            f"{ft.id_column!r} (have {list(df.columns)})"
        )

    def _warn_missing(label: str, cols: list[str] | None) -> None:
        if not cols:
            return
        missing = [c for c in cols if c not in df.columns]
        if missing:
            logger.warning(
                "feature_table %r: %s missing from parquet: %s",
                ft.id, label, missing,
            )

    _warn_missing("feature_columns", ft.feature_columns)
    _warn_missing("categorical_columns", ft.categorical_columns)
    _warn_missing("spatial_pre_columns", ft.spatial_pre_columns)
    _warn_missing("spatial_post_columns", ft.spatial_post_columns)
    _warn_missing("depth_columns", ft.depth_columns)
