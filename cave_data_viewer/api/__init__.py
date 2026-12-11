import logging
import os
import time
from pathlib import Path

from flask import Flask, send_from_directory
from flask_cors import CORS

from .auth import auth_required, is_dev_bypass
from .config import configure_app
from .errors import register_error_handlers
from .endpoints import api_bp
from .json_provider import NumpyJSONProvider
from .services.decoration import init_decoration_service
from .services.longlived_registry import LonglivedRegistry
from .services.observability import init_observability
from .services.object_store import (
    build_info_store,
    build_l2_stores,
    build_userdata_store,
)
from .services.recipe_registry import RecipeRegistry
from .services.revalidation import RevalidationExecutor
from .services.request_state import init_request_state
from .services.timing import init_timing


# The app is served as a "local" CAVE service under a fixed path prefix
# (`<host>/cave-diver`), alongside the other path-mounted services. Every
# route — the API blueprint and the SPA — lives under this prefix; the
# frontend mirrors it via Vite `base` / router basename. Defined in one
# place so the prefix is a single source of truth.
URL_PREFIX = "/cave-diver"

SERVICE_NAME = "cave-diver"

_STARTUP_LOG = logging.getLogger("cdv.startup")


def create_app(config_overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.json = NumpyJSONProvider(app)
    configure_app(app, overrides=config_overrides)
    # First hook registered, so every later `before_request` (timing,
    # request-state) already sees `g.request_id`, and every log record
    # emitted from here on is structured JSON.
    init_observability(app, service_name=SERVICE_NAME)
    # Monotonic: `/stats` reports how long this *process* has been up, and
    # wall-clock would jump under NTP correction.
    app.extensions["dcv_started_at"] = time.monotonic()
    _wire_feature_tables_base_uri(app)
    _report_startup_config(app)
    _init_deployment_config_caches(app)
    # Only install CORS when an operator explicitly listed origins.
    # `supports_credentials=True` with a permissive/vestigial origin list
    # is how a cookie-authenticated API leaks itself to any page that
    # happens to be named; with no configured origins the SPA is
    # same-origin anyway and no CORS headers should be emitted at all.
    cors_origins = app.config.get("CORS_ORIGINS") or []
    if cors_origins:
        CORS(
            app,
            resources={f"{URL_PREFIX}/api/*": {"origins": cors_origins}},
            supports_credentials=True,
        )
    register_error_handlers(app)
    # Order matters:
    #   1. Longlived registry must be ready before any cache that uses
    #      retention-class resolution.
    #   2. The shared catalog revalidator must exist before registries that
    #      schedule dataset/manifest refreshes.
    #   3. The L2 writer + per-cell cache instances must be built before
    #      `init_decoration_service`, which now consumes the shared
    #      `dcv_l2_writer` for its own L2-write fan-out.
    _init_longlived_registry(app)
    _init_catalog_revalidator(app)
    app.extensions["dcv_recipe_registry"] = RecipeRegistry.from_app(app)
    _init_userdata_store(app)
    _init_l2_immutable_caches(app)
    _init_cold_fetch_pool(app)
    init_decoration_service(app)
    init_timing(app)
    init_request_state(app)
    app.register_blueprint(api_bp, url_prefix=f"{URL_PREFIX}/api/v1")
    _register_spa(app)
    return app


def _report_startup_config(app: Flask) -> None:
    """Log one `startup_summary` record, then refuse to boot with no config.

    Everything an operator asks in the first minute of a bad deploy —
    which YAMLs did this pod find, is the L2 cache on, is auth bypassed,
    how many workers — in one greppable JSON line, emitted before any
    request can muddy the log. The `require_datastack_config` call runs
    *after* the log line on purpose: when it raises, the line that says
    which directories were searched is already out.
    """
    from .services.datastack_config import (
        require_datastack_config,
        startup_config_report,
    )
    from .. import __version__

    # Configure caveclient's server-metadata cache before any client is
    # built. Off unless enabled here, so scripts and tests importing the
    # package are unaffected.
    from .cave import configure_server_metadata_cache

    metadata_cache = configure_server_metadata_cache()

    from .services.swr import configure_memory_budget

    budget_mb = max(0, int(app.config.get("CACHE_MEMORY_BUDGET_MB") or 0))
    configure_memory_budget(budget_mb * 1024 * 1024)

    with app.app_context():
        report = startup_config_report()
        bucket = app.config.get("GCS_CACHE_BUCKET")
        userdata_bucket = app.config.get("GCS_USERDATA_BUCKET")
        _STARTUP_LOG.info(
            "startup_summary",
            extra={
                "version": __version__,
                "config": report,
                "l2_cache": (
                    f"gs://{bucket}/{app.config.get('GCS_CACHE_PREFIX') or ''}"
                    if bucket
                    else "disabled"
                ),
                "userdata_store": (
                    f"gs://{userdata_bucket}/"
                    f"{app.config.get('GCS_USERDATA_PREFIX') or ''}"
                    if userdata_bucket
                    else "disabled"
                ),
                "dev_auth_bypass": is_dev_bypass(),
                "cors_origins": list(app.config.get("CORS_ORIGINS") or []),
                "max_partners": app.config.get("MAX_PARTNERS"),
                "cache_memory_budget_mb": budget_mb or "unlimited",
                "cave_metadata_cache": metadata_cache,
                "workers": os.environ.get("CDV_WORKERS"),
                "threads": os.environ.get("CDV_THREADS"),
            },
        )
        require_datastack_config(app.config["ALLOW_EMPTY_CONFIG"])


def _init_deployment_config_caches(app: Flask) -> None:
    """Create app-isolated caches for mtime-watched deployment YAML.

    The loaders still validate file signatures on every access so edits are
    visible without a restart. ``ImmutableCache`` supplies only the bounded,
    locked LRU storage; the signature remains the freshness authority.
    """
    from .services.swr import ImmutableCache

    app.extensions["dcv_datastack_config_cache"] = ImmutableCache(maxsize=64)
    app.extensions["dcv_aligned_volume_config_cache"] = ImmutableCache(maxsize=64)


def _init_catalog_revalidator(app: Flask) -> None:
    """Own the deduplicating worker pool shared by mutable catalogs.

    Feature-table manifests and dataset recipe overlays are both small,
    operator-controlled GCS/file catalogs with identical SWR refresh needs.
    Keeping one executor on ``app.extensions`` makes ownership explicit and
    prevents either registry from creating per-request threads or a private
    pool that other catalogs cannot reuse.
    """
    app.extensions["dcv_catalog_revalidator"] = RevalidationExecutor(
        app,
        max_workers=app.config["CATALOG_REVALIDATION_WORKERS"],
        thread_name_prefix="cdv-catalog-reval",
    )


def _init_longlived_registry(app: Flask) -> None:
    """TTL-cached reader of the per-datastack longlived-versions marker
    files. Single instance per app; consulted at every cache-key
    construction site that needs to know whether a mat_version should
    land in the longlived (1–2 year) or default (2 day) L2 partition.
    """
    info_store = build_info_store(app)
    ttl = float(app.config.get("LONGLIVED_VERSIONS_TTL_SECONDS", 300))
    app.extensions["dcv_longlived_registry"] = LonglivedRegistry(
        info_store=info_store,
        ttl_seconds=ttl,
    )


def _init_cold_fetch_pool(app: Flask) -> None:
    """One app-owned pool for request-path cold decoration fetches.

    `lookup_decorations` used to build a fresh `ThreadPoolExecutor` per
    request that had cold jobs, and abandon it (`shutdown(wait=False)`)
    when a fetch wedged. Under a burst on a cold pod that is an unbounded
    thread factory: every concurrent request spawns up to 8 more threads
    with nothing capping the total. A single bounded pool makes the
    concurrency a property of the process, and the single-flight in
    `swr.py` means N requests for the same table now share one job
    instead of each occupying a worker.

    Size 8 matches the old per-request ceiling. No shutdown hook here:
    `services/lifecycle.py` owns process teardown and drops this pool
    (`cancel_futures=True`) between the revalidators and the L2 drain. An
    abandoned cold fetch costs a cache entry, nothing more.
    """
    from concurrent.futures import ThreadPoolExecutor

    app.extensions["dcv_cold_fetch_pool"] = ThreadPoolExecutor(
        max_workers=8, thread_name_prefix="cdv-cold-fetch"
    )


def _init_userdata_store(app: Flask) -> None:
    """Per-user JSON/YAML store (currently personal recipes), in its own
    bucket (`CDV_GCS_USERDATA_BUCKET`), separate from the cache. None when
    that bucket isn't configured — the recipes endpoints surface that as
    `{enabled: false, reason: "no_bucket"}` so the SPA falls back to a
    localStorage-only mode without UX friction."""
    app.extensions["dcv_userdata_store"] = build_userdata_store(app)


def _init_l2_immutable_caches(app: Flask) -> None:
    """Build the immutable-data `LayeredSwrCache` instances + the shared
    L2 write executor.

    Caches built here:
      - `dcv_synapse_cache`           — materialized synapse DataFrames (per-cell)
      - `dcv_spatial_features_cache`  — `CachedSpatialFeatures` per cell
      - `dcv_unique_values_cache`     — column-value dict per (ds, mv, table)

    Note: there's no `dcv_soma_summary_cache`. Soma-summary data is read
    directly from the bulk `num_soma` decoration cache — that bulk cache
    holds `{root_id: row}` for every root in the soma table and is
    already L2-backed. A separate per-cell partition would just shadow
    a subset of the bulk cache's data.

    All three use `LayeredImmutableCache`: the cache key pins
    `mat_version` (or otherwise frozen invariants for unique_values),
    so a hit is bit-identical to what the source would return. SWR
    semantics (soft/hard TTL gating, background revalidation) don't
    apply — bucket lifecycle handles expiry.

    All extensions are present regardless of `GCS_CACHE_BUCKET`; when
    the bucket isn't configured, the LayeredSwrCache wrappers carry
    `l2=None` and short-circuit cleanly to L1-only behavior, so call
    sites don't need a bucket-presence branch.

    The shared `dcv_l2_writer` is consumed by every `LayeredSwrCache`
    in the app (the three here, plus `DecorationService`'s four). One
    executor for all L2 writes — cleaner shutdown semantics
    (`services/lifecycle.py::_drain_l2_writer` waits on the single
    writer, with a deadline) and no executor proliferation as new cache
    kinds get added.

    The writer is a `BoundedExecutor`, not a plain pool: each queued job
    closes over a whole DataFrame, so an unbounded queue turns a GCS
    slowdown into unbounded memory growth. Past `max_queue` the write is
    dropped and counted — an L2 write is an optimization, and the next
    request refetches.
    """
    from .services.cache_lifecycle import retention_class_for
    from .services.executors import BoundedExecutor
    from .services.swr import (
        ImmutableCache,
        LayeredImmutableCache,
        LayeredSwrCache,
        SwrCache,
    )

    l2 = build_l2_stores(app)
    # One graph per app. DecorationService consumes these exact adapters
    # instead of rebuilding an equivalent graph (and therefore another set
    # of lazy GCS clients) during its own initialization.
    app.extensions["dcv_l2_stores"] = l2
    if l2:
        app.extensions["dcv_l2_writer"] = BoundedExecutor(
            max_workers=4,
            max_queue=64,
            thread_name_prefix="cdv-l2-write",
            label="l2_writer",
        )
    else:
        app.extensions["dcv_l2_writer"] = None
    writer = app.extensions["dcv_l2_writer"]

    def _resolve_retention(key) -> str:
        # Cache keys are tuples whose first two elements are
        # (cache_ds, mat_version). Per-cache key shape varies after
        # those: synapse is `(ds, mv, sha)`, spatial_features is
        # `(ds, mv, root_id, soma_table, digest)`, unique_values is
        # `(ds, mv, table)`. The retention only cares about (ds, mv) —
        # uniform across all kinds.
        if not isinstance(key, tuple) or len(key) < 2:
            return "default"
        ds, mat_version = key[0], key[1]
        registry = app.extensions.get("dcv_longlived_registry")
        if registry is None:
            return "default"
        return retention_class_for(registry, ds, mat_version)

    def _l2_for_kind(kind: str):
        if not l2:
            return None
        return {retention: l2[retention][kind] for retention in l2}

    # The four immutable L1+L2 caches below all use `LayeredImmutableCache`:
    # their keys pin enough invariants (typically `(ds, mat_version, ...)`)
    # that any hit is bit-identical to a fresh fetch. No soft/hard TTL
    # gating — bucket lifecycle on the L2 layer is the single source of
    # L2 expiry.

    app.extensions["dcv_synapse_cache"] = LayeredImmutableCache(
        maxsize=4096,  # # of distinct (ds, mv, syn-hash) entries in memory
        l2=_l2_for_kind("synapse"),
        executor=writer,
        retention_resolver=_resolve_retention,
    )
    app.extensions["dcv_spatial_features_cache"] = LayeredImmutableCache(
        maxsize=256,  # entries can be a few MB on heavily-connected neurons
        l2=_l2_for_kind("spatial_features"),
        executor=writer,
        retention_resolver=_resolve_retention,
    )
    app.extensions["dcv_unique_values_cache"] = LayeredImmutableCache(
        maxsize=512,  # # of distinct (ds, mv, table) entries
        l2=_l2_for_kind("unique_values"),
        executor=writer,
        retention_resolver=_resolve_retention,
    )

    # Cell_id universe cache. One entry per (cache_ds, mat_version,
    # lookup_view) holding the full {cell_id ↔ root_id} mapping at
    # that materialization. Immutable by construction (mat_versions are
    # frozen). First user / first pod on a new mat_version pays the
    # CAVE round-trip; every subsequent user and pod hits warm via
    # the shared L2 (GCS) layer. Replaces the per-process TTLCache
    # that used to live in `services/cell_id.py:_universe_mat`.
    app.extensions["dcv_cell_id_universe_cache"] = LayeredImmutableCache(
        maxsize=64,  # per-pod L1 — generous; entries are single-digit MB
        l2=_l2_for_kind("cell_id_universe"),
        executor=writer,
        retention_resolver=_resolve_retention,
    )

    # Feature-explorer embedding frames. L1-only (per-pod) — deliberately
    # NOT GCS/L2-backed. Unlike the caches above (which mirror expensive
    # CAVE query results that have no bucket-resident source), an embedding
    # frame's source IS a static GCS parquet, co-located in-region with the
    # server. An L2 mirror would just be a second — and, re-serialized,
    # usually larger — bucket copy of an already-fast read, for the marginal gain
    # of skipping a parquet parse. So: keep the per-pod parsed-DataFrame
    # cache, skip GCS. Immutable per (cache_ds, feature_table_id,
    # parquet_uri); a repoint to a new parquet routes to a fresh entry.
    # Entries are full in-memory DataFrames (single-digit MB up to ~200MB
    # for a 500k-row embedding), so maxsize is conservative.
    app.extensions["dcv_embedding_frame_cache"] = ImmutableCache(maxsize=32)

    # Datastack-info cache: long-TTL (24h via CACHE_INFO_TTL_SECONDS).
    # Holds the dict returned by `client.info.get_datastack_info()` per
    # datastack — aligned_volume, soma_table, synapse_table, viewer
    # resolution, viewer_site. These fields are stable properties of the
    # datastack and don't shift with mat_version, so a 24h TTL is the
    # right balance: long enough to be effectively cached across an
    # exploration session, bounded enough that an operator-level change
    # (rare; e.g. a renamed aligned_volume) propagates within a day.
    #
    # Plain `SwrCache` (no L2): payload is ~1KB so the GCS infrastructure
    # overhead isn't worth it. A pod restart pays one CAVE info-service
    # round-trip per datastack — sub-200ms — to refill.
    #
    # Materialization-version-dependent metadata (the `versions` list,
    # per-mat-version table list) lives on the short-TTL
    # `dcv_table_meta_cache` app extension below — those genuinely shift on
    # the order of hours as new materializations roll over.
    soft_info = app.config["CACHE_INFO_TTL_SECONDS"]
    app.extensions["dcv_datastack_info_cache"] = SwrCache(
        soft_ttl=soft_info,
        hard_ttl=soft_info,
        maxsize=64,
    )

    # Feature-explorer manifest cache. Unlike the immutable caches above,
    # this one has real TTLs: soft is the freshness window (manifest edits
    # propagate within ~5 min via background SWR refresh), hard bounds how
    # long we'll serve stale data if refresh keeps failing. L1-only — the
    # manifest is small (single-digit kB) so the GCS infrastructure overhead
    # isn't worth it. Key shape: `(datastack,)` — the URI is a
    # deterministic function of CDV_FEATURE_TABLES_BASE_URI + the
    # datastack name, so we don't need to key on it.
    soft_manifest = app.config["CACHE_EMBEDDING_MANIFEST_SOFT_TTL_SECONDS"]
    hard_manifest = app.config["CACHE_EMBEDDING_MANIFEST_HARD_TTL_SECONDS"]
    app.extensions["dcv_embedding_manifest_cache"] = SwrCache(
        soft_ttl=soft_manifest,
        hard_ttl=hard_manifest,
        maxsize=64,
    )

    # Short-lived CAVE table/version/view metadata. App-owned rather than a
    # module singleton so separate Flask apps cannot share entries or inherit
    # whichever TTL the first app happened to configure. Equal soft/hard TTLs
    # preserve the old strict-expiry behavior (no stale serving/revalidation).
    table_meta_ttl = app.config["CACHE_TABLE_META_TTL_SECONDS"]
    app.extensions["dcv_table_meta_cache"] = SwrCache(
        soft_ttl=table_meta_ttl,
        hard_ttl=table_meta_ttl,
        maxsize=512,
    )

    # Standardized feature-matrix cache. L1-only, immutable: a
    # (cache_ds, ft_id, feature_subset_digest) triple uniquely determines
    # the z-scored matrix + row→cell_id map (the parquet at a given URI is
    # fixed, the feature subset is the digest). The matrix isn't worth
    # serializing to L2 — the parquet itself is cached per-pod via
    # dcv_embedding_frame_cache (also L1-only), and standardizing a
    # cached frame is fast (~10-50ms for 100k cells).
    app.extensions["dcv_embedding_matrix_cache"] = ImmutableCache(maxsize=32)

    # SVD cache for PCA + Mahalanobis projections. Keyed on the same
    # (cache_ds, ft_id, feature_subset_digest) triple as the matrix cache
    # — one SVD per (table, subset), reused for any k_pca slice and for
    # full-whitening Mahalanobis. L1-only: the components matrix is
    # n_features^2 floats, negligible to refit from the cached matrix
    # (~5-50ms), and the matrix itself is the larger cache entry.
    app.extensions["dcv_embedding_pca_cache"] = ImmutableCache(maxsize=32)

    # Per-column histogram summaries (numeric bin counts or categorical
    # per-value counts). Keyed on (cache_ds, ft_id, column, dec_tuple,
    # mat_version, n_bins). Tiny payload — hundreds of bytes per entry —
    # and immutable by construction, so this is the highest-value L2
    # cache in the feature explorer: every user opening the Selection
    # Builder on a popular column pays one ~30ms GCS read instead of
    # re-binning 94k values.
    app.extensions["dcv_column_histogram_cache"] = LayeredImmutableCache(
        maxsize=512,
        l2=_l2_for_kind("column_histograms"),
        executor=writer,
        retention_resolver=_resolve_retention,
    )


def _wire_feature_tables_base_uri(app: Flask) -> None:
    """Wire the CDV_FEATURE_TABLES_BASE_URI env var into app.config.

    Feature-table catalog base URI. The loader joins this with
    "feature_tables/<datastack>/" to find a datastack's per-file FT
    YAMLs. Read once at boot; the manifest cache key is just
    `(datastack,)` because the URI is a deterministic function of
    this value + the datastack name.

    Default: the same repo-root config bundle the datastack YAML loader
    searches, as a `file://` URI — resolved through
    :func:`services.datastack_config._repo_root_config_dir`, which only
    accepts the directory when it carries a `datastacks/` subdirectory.
    That gate is what keeps a wheel install from pointing the feature-table
    catalog at a stray `site-packages/config` belonging to some other
    distribution. When the gate rejects it, fall back to the Docker
    bind-mount target `/app/config/`, which is where a deployed image's
    config lives even before the mount is populated.

    The directory need not exist at boot — an empty / missing dir produces
    an empty manifest, which is the correct behavior under the "no bundled
    defaults" policy. Override at deploy time for production
    (`gs://<bucket>/`) or alternate bind-mount layouts.
    """
    base_uri = os.environ.get("CDV_FEATURE_TABLES_BASE_URI")
    if not base_uri:
        from .services.datastack_config import _repo_root_config_dir

        root = _repo_root_config_dir() or Path("/app/config")
        base_uri = f"file://{root}/"
    if not base_uri.endswith("/"):
        base_uri += "/"
    app.config["FEATURE_TABLES_BASE_URI"] = base_uri


def _register_spa(app: Flask) -> None:
    """Serve the built React SPA for non-API routes when the build output
    is on disk.

    The Vite build produces `frontend/dist/` with `index.html` + an
    `assets/` subtree. In production (Docker) we copy that into the
    image and Flask serves it directly — same-origin with the API,
    which keeps the middle-auth cookie flow simple. In dev nobody has
    `frontend/dist/`, so this is a no-op and Vite's dev server (port
    5173, proxying `/api/*` to Flask on 5001) handles the SPA.

    Path resolution order: `CDV_SPA_DIR` env var → `frontend/dist`
    relative to CWD. The latter matches the dev repo layout when a
    developer runs `npm run build` for any reason.

    Routing:
      - `/<path>` returns the file at `frontend/dist/<path>` if it
        exists (covers `assets/*`, `vite.svg`, etc.).
      - Otherwise returns `index.html` so React Router can handle the
        client-side route (`/neuron/...`, `/table/...`, etc.).
      - `/api/*` is unaffected — Flask's URL matcher prefers the more
        specific blueprint route.

    Auth model — pattern borrowed from CAVEconnectome/Tourguide
    (`flask_app/api.py`):
      - SPA shell (`index.html`) is gated behind `@auth_required`. A
        user landing on a shared URL like `/neuron/864...` first hits
        middle-auth's redirect-to-login, signs in, and is bounced back
        to the same URL with a `middle_auth_token=...` query param.
        middle-auth-client cashes that into a cookie, redirects to the
        clean URL, and the SPA loads with the cookie set. Subsequent
        XHR calls to `/api/v1/...` carry the cookie automatically
        (same-origin).
      - Static assets (JS/CSS/icons referenced from index.html) are
        NOT auth-gated. Auth providers can't redirect-back through XHR
        asset loads — the redirect-and-callback flow only makes sense
        for top-level navigations. Asset requests carry the same cookie
        the original document carried, so they're effectively gated by
        the document's auth even without a per-request decorator.
      - Dev mode: `CDV_DEV_AUTH_BYPASS=1` makes `auth_required` a
        no-op (see `auth.py`), so local testing doesn't need a CAVE
        token in cookies.
    """
    spa_dir_str = os.environ.get("CDV_SPA_DIR") or "frontend/dist"
    spa_dir = Path(spa_dir_str).resolve()
    if not (spa_dir / "index.html").is_file():
        return  # dev mode — Vite serves the SPA

    # Auth-gated shell handler. Defined separately so the decorator only
    # wraps the index.html branch — assets stay public.
    @auth_required
    def _serve_spa_index():
        resp = send_from_directory(spa_dir, "index.html")
        # `index.html` references hashed asset filenames; the browser
        # MUST re-validate it on every load so a deploy that changes
        # those hashes is picked up immediately. Without this header,
        # browsers cache index.html (sometimes for hours) and continue
        # serving stale JS even after a docker push. The hashed assets
        # themselves are immutable per build, so they get cached long
        # by their default headers.
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route(f"{URL_PREFIX}/", defaults={"path": ""})
    @app.route(f"{URL_PREFIX}/<path:path>")
    def _serve_spa(path: str):
        # Static assets get streamed straight off disk, no auth gate.
        # SPA history routes (no matching file) flow through the
        # auth-required shell handler so the user lands logged in.
        if path and (spa_dir / path).is_file():
            resp = send_from_directory(spa_dir, path)
            # Hashed bundles (e.g. assets/index-DzLY8k3E.js) are
            # immutable per build — content-addressed by Vite. Long
            # max-age is correct here; the index.html `no-cache` above
            # ensures clients pick up new hash references on each
            # navigation, so they fetch the new bundle URL anyway.
            if path.startswith("assets/"):
                resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return resp
        return _serve_spa_index()
