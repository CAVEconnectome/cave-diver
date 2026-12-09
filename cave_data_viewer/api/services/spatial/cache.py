"""Cached SpatialProvider invocation.

Cache key: `(datastack, mat_version, root_id, soma_table, syn_position_prefix,
desired_resolution, provider_cache_key)` — the last component invalidates
when the provider name or its params change. Cortex hit rate is unchanged
under steady-state config.

Saves ~1.2s per warm plot request on a 5K-synapse cell. Failures are not
cached — a transient CAVE error during the first compute shouldn't poison
the cache for the TTL window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from ...caches import config_digest
from ..cache_accessors import (
    get_spatial_features_cache,
    spatial_features_cache_key,
)
from ..keys import is_live
import time as _time

from ..timing import record_stage, timer
from .protocol import SpatialProvider, SummaryPanel


@dataclass(frozen=True)
class CachedSpatialFeatures:
    """Provider output bundled for caching.

    `intrinsic` is `{partner_root_id: {feature_name: value}}` — partner-intrinsic
    features (same value for both directions).
    `per_direction_in` / `per_direction_out` are `{feature_name: {partner_root_id: value}}`
    — per-direction features that the bundle assembler routes into single- or
    Both-tab columns.
    `summary_panels` is the list of cell-level panels (e.g. depth histogram).
    """
    intrinsic: dict[int, dict[str, float]]
    per_direction_in: dict[str, dict[int, float]]
    per_direction_out: dict[str, dict[int, float]]
    summary_panels: tuple[SummaryPanel, ...]

    @classmethod
    def empty(cls) -> "CachedSpatialFeatures":
        return cls(intrinsic={}, per_direction_in={}, per_direction_out={}, summary_panels=())


def compute_spatial_features_cached(
    *,
    nq,
    provider: SpatialProvider,
    decoration_lookup: dict[int, dict[str, Any]],
    root_soma_position_nm: list[float] | None,
) -> CachedSpatialFeatures:
    """Run the provider, cached on `(nq identity, provider identity)`.

    Augments `decoration_lookup` with the queried root's soma position
    when missing, so the cache entry is reusable from either the
    connectivity endpoint (which includes the root in `decoration_lookup`)
    or the plot endpoint (which doesn't). The cortex provider's intrinsic
    features for the root then carry `soma_depth`/`soma_x`/`soma_z` on
    every cache hit.
    """
    # Live mode skips the cache: keying under literal mat_version="live"
    # would otherwise persist transient state under one key and serve it
    # to subsequent live requests as if fresh. Same rule as
    # `NeuronQuery._cache_key` for the synapse df. The 1.2s recompute
    # cost is acceptable on the live path; warm plot requests in mat
    # mode are the wins this cache is for.
    cache = get_spatial_features_cache() if not is_live(nq.mat_version) else None
    # `config_digest` rolls every knob that shapes the cached payload
    # into a single hash; the accessor's key builder applies
    # cache_datastack + assembles the final tuple shape the cache uses.
    digest = config_digest({
        "syn_position_prefix": nq.synapse_position_prefix,
        "desired_resolution": list(nq.desired_resolution),
        "spatial_provider": provider.cache_key(),
    })
    key = spatial_features_cache_key(
        nq.datastack, nq.mat_version, nq.root_id, nq.soma_table,
        config_digest=digest,
    )
    def _compute() -> CachedSpatialFeatures:
        lookup = decoration_lookup
        if (
            root_soma_position_nm is not None
            and int(nq.root_id) not in lookup
        ):
            lookup = {
                **lookup,
                int(nq.root_id): {"pt_position": root_soma_position_nm},
            }

        partner_soma_positions: dict[int, list[float]] = {}
        for rid, rec in lookup.items():
            pos = provider.soma_position_from_row(rec)
            if pos is not None:
                partner_soma_positions[int(rid)] = pos

        # Always pull both directions. `_synapse_df` is cached so the side
        # the caller doesn't want costs ~zero, and including it in the
        # cached result lets a future request that *does* want it skip
        # the compute.
        syn_df_in = nq._synapse_df("post")
        syn_df_out = nq._synapse_df("pre")

        with timer("attach_spatial_features"):
            intrinsic = provider.intrinsic_features(
                root_soma_position_nm=root_soma_position_nm,
                partner_soma_positions=partner_soma_positions,
            )
            per_direction_in = provider.per_direction_features(
                direction="in",
                syn_df=syn_df_in,
                partner_root_id_column="pre_pt_root_id",
                syn_position_prefix=nq.synapse_position_prefix,
            )
            per_direction_out = provider.per_direction_features(
                direction="out",
                syn_df=syn_df_out,
                partner_root_id_column="post_pt_root_id",
                syn_position_prefix=nq.synapse_position_prefix,
            )
            with timer("synapse_depth_profile"):
                panels = tuple(provider.summary_panels(
                    syn_df_in=syn_df_in,
                    syn_df_out=syn_df_out,
                    syn_position_prefix=nq.synapse_position_prefix,
                ))

        return CachedSpatialFeatures(
            intrinsic=intrinsic,
            per_direction_in=per_direction_in,
            per_direction_out=per_direction_out,
            summary_panels=panels,
        )

    if cache is None:
        return _compute()

    # Time the lookup itself so a cold-pod L2 promotion shows up under
    # `spatial_features_l2_hit` (the deserialization cost on a heavy 5K-cell
    # frame is non-trivial) rather than disappearing into the caller's
    # surrounding wall-time. `get_or_fetch_with_layer` additionally makes
    # the ~1.2s cold compute single-flighted: two panels of the same
    # neuron rendering concurrently used to each run it.
    t0 = _time.perf_counter()
    value, layer = cache.get_or_fetch_with_layer(key, _compute)
    elapsed_ms = (_time.perf_counter() - t0) * 1000.0
    if layer in ("l1", "l2"):
        record_stage(f"spatial_features_{layer}_hit", elapsed_ms)
    elif layer == "wait":
        record_stage("spatial_features_single_flight_wait", elapsed_ms)
    return value
