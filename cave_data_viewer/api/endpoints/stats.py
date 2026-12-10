"""In-process cache and executor counters.

``/stats`` answers the question a request id cannot: "was this pod cold?"
A slow ``/connectivity`` with `cave_ms` dominating and ``hits_l1: 0`` on
the decoration caches is a cold pod paying CAVE round-trips; the same
latency with a climbing ``l2_write_drops`` is a wedged GCS writer. Neither
is visible from one request's timing line.

Deliberately cheap and side-effect-free: every number here is a counter
already maintained on the hot path, read under the lock that protects it.
No CAVE call, no GCS call, no cache warming — safe to poll from a
dashboard at whatever interval an operator likes.

Counters are per-pod and reset on restart. Under horizontal scaling a
single scrape describes one worker process, not the deployment.
"""

import time

from flask import Blueprint, current_app, jsonify

from ... import __version__
from ..auth import auth_required
from ..services.swr import memory_budget

bp = Blueprint("stats", __name__)

# Extensions that expose `stats()` but are not caches. They are reported
# under their own top-level keys with their own shapes, so the generic
# cache sweep must skip them rather than render an executor as a cache
# with eight missing fields.
_NON_CACHE_EXTENSIONS = frozenset(
    {
        "dcv_catalog_revalidator",
        "dcv_l2_writer",
        "dcv_decoration",
    }
)


def _cache_name(extension_key: str) -> str:
    """`dcv_synapse_cache` → `synapse`. The `dcv_` prefix is an
    app-extension namespace and `_cache` is noise once every key in the
    object is a cache."""
    name = extension_key[len("dcv_"):]
    if name.endswith("_cache"):
        name = name[: -len("_cache")]
    return name


def _safe_stats(obj) -> dict | None:
    """`obj.stats()` when it exists and works, else None.

    A stats endpoint that 500s because one counter object is in an
    unexpected state is worse than useless — it fails exactly when an
    operator is trying to find out what is wrong.
    """
    stats = getattr(obj, "stats", None)
    if not callable(stats):
        return None
    try:
        result = stats()
    except Exception:  # pragma: no cover - defensive
        return None
    return result if isinstance(result, dict) else None


def _pool_stats(pool) -> dict | None:
    """Best-effort view of a plain `ThreadPoolExecutor`.

    It exposes no public introspection, so this reads the private
    attributes defensively: they have been stable across CPython 3.8+,
    and a missing one degrades to an omitted field rather than an error.
    """
    if pool is None:
        return None
    out: dict = {}
    max_workers = getattr(pool, "_max_workers", None)
    if isinstance(max_workers, int):
        out["max_workers"] = max_workers
    threads = getattr(pool, "_threads", None)
    if threads is not None:
        out["threads"] = len(threads)
    work_queue = getattr(pool, "_work_queue", None)
    if work_queue is not None:
        try:
            out["queue_depth"] = work_queue.qsize()
        except Exception:  # pragma: no cover - defensive
            pass
    out["shutdown"] = bool(getattr(pool, "_shutdown", False))
    return out


@bp.route("/stats", methods=["GET"])
@auth_required
def stats():
    """Per-pod cache / executor counters. Auth-gated: the cache key space
    (datastack names, table names) is not public information."""
    extensions = current_app.extensions
    started_at = extensions.get("dcv_started_at")

    caches: dict[str, dict] = {}
    for key, value in extensions.items():
        if not key.startswith("dcv_") or key in _NON_CACHE_EXTENSIONS:
            continue
        cache_stats = _safe_stats(value)
        if cache_stats is not None:
            caches[_cache_name(key)] = cache_stats

    revalidators: dict[str, dict] = {}
    catalog_stats = _safe_stats(extensions.get("dcv_catalog_revalidator"))
    if catalog_stats is not None:
        revalidators["catalog"] = catalog_stats

    tickets = 0
    decoration = extensions.get("dcv_decoration")
    if decoration is not None:
        # The decoration service owns its four caches as attributes rather
        # than as app extensions, so the sweep above cannot see them —
        # and they are the ones an operator most often wants.
        for kind in ("num_soma", "table"):
            for live in (False, True):
                cache = decoration.cache_for(kind, live)
                cache_stats = _safe_stats(cache)
                if cache_stats is not None:
                    suffix = "live" if live else "mat"
                    caches[f"decoration_{kind}_{suffix}"] = cache_stats
        decoration_reval = _safe_stats(getattr(decoration, "executor", None))
        if decoration_reval is not None:
            revalidators["decoration"] = decoration_reval
        service_stats = _safe_stats(decoration) or {}
        tickets = service_stats.get("tickets", 0)

    from ..cave import server_metadata_cache_stats

    payload = {
        "version": __version__,
        "uptime_s": (
            round(time.monotonic() - started_at, 1)
            if isinstance(started_at, (int, float))
            else None
        ),
        "caches": caches,
        # The byte limit shared by every cache above, and how full it is.
        "cache_memory": memory_budget.stats(),
        "revalidators": revalidators,
        "l2_writer": _safe_stats(extensions.get("dcv_l2_writer")),
        "tickets": tickets,
        # caveclient's own server-metadata registry. Reported as its own key
        # rather than under `caches`: it has its own counter names, and
        # padding them into the per-cache counter shape would mean inventing
        # zeros for tiers it does not have.
        "cave_metadata_cache": server_metadata_cache_stats(),
    }
    cold_fetch = _pool_stats(extensions.get("dcv_cold_fetch_pool"))
    if cold_fetch is not None:
        payload["cold_fetch_pool"] = cold_fetch
    return jsonify(payload)
