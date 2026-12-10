import os

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix


_DEFAULTS = {
    "GLOBAL_SERVER_ADDRESS": None,
    "DEFAULT_DATASTACK": None,
    # Empty by default: the deployed SPA is same-origin with the API
    # (Flask serves `frontend/dist` under the same prefix), so no
    # deployment needs cross-origin credentialed requests. `CORS(...)`
    # is skipped entirely when this is empty — a default that echoed a
    # dev origin back with `supports_credentials` is a cookie-theft
    # surface nobody asked for. Local dev sets
    # `CDV_CORS_ORIGINS=http://localhost:5173` if it wants to bypass the
    # Vite proxy.
    "CORS_ORIGINS": [],
    "SPELUNKER_URL": "https://spelunker.cave-explorer.org",
    "CACHE_TABLE_META_TTL_SECONDS": 60 * 60,
    "CACHE_INFO_TTL_SECONDS": 24 * 60 * 60,
    "CACHE_DECORATION_SOFT_TTL_SECONDS": 4 * 60 * 60,
    "CACHE_DECORATION_HARD_TTL_SECONDS": 24 * 60 * 60,
    "CACHE_DECORATION_LIVE_SOFT_TTL_SECONDS": 5 * 60,
    "CACHE_DECORATION_LIVE_HARD_TTL_SECONDS": 30 * 60,
    # Feature Explorer manifest cache. Soft TTL is the freshness window —
    # manifest edits propagate within this interval (the next /embeddings
    # request after the soft TTL elapses returns the stale entry and
    # triggers a background refresh). Hard TTL bounds how long stale
    # data is served if refresh keeps failing; past that, the next caller
    # pays a synchronous fetch and any error surfaces loudly.
    "CACHE_EMBEDDING_MANIFEST_SOFT_TTL_SECONDS": 5 * 60,
    "CACHE_EMBEDDING_MANIFEST_HARD_TTL_SECONDS": 60 * 60,
    "CACHE_RECIPE_CATALOG_SOFT_TTL_SECONDS": 5 * 60,
    "CACHE_RECIPE_CATALOG_HARD_TTL_SECONDS": 24 * 60 * 60,
    "DECORATION_REVALIDATION_WORKERS": 4,
    # Shared by small operator-controlled catalogs (feature-table manifests
    # and dataset recipe overlays). RevalidationExecutor deduplicates by its
    # namespaced key, so repeated stale requests cannot spawn a thread storm.
    "CATALOG_REVALIDATION_WORKERS": 2,
    # Boot with zero datastack YAMLs. Off by default: a pod whose config
    # mount is missing otherwise boots "fine" and serves an empty picker,
    # which reads to an operator as a broken app rather than a broken
    # mount. Set `CDV_ALLOW_EMPTY_CONFIG=1` for the rare deployment (or
    # test harness) that legitimately starts with no datastacks.
    "ALLOW_EMPTY_CONFIG": False,
    "LINK_TEMPLATE_DIR": None,
    "PLOT_TEMPLATE_DIR": None,
    "DATASTACK_CONFIG_DIR": None,
    "ALIGNED_VOLUME_CONFIG_DIR": None,
    # Deployment-independent dataset content. RecipeRegistry overlays
    # `<base>/recipes/<datastack>/*.yaml` on deployment-backed recipes.
    "CONTENT_BASE_URI": None,
    # GCS-backed L2 cache. Unset (None) → L2 disabled, every cache is
    # in-process only. When set, decoration mat caches
    # and the synapse-df cache also persist to GCS so cross-pod reads
    # warm a cold L1 in ~30ms instead of paying a multi-second CAVE
    # refetch. Only the bucket name is required; ADC supplies auth.
    "GCS_CACHE_BUCKET": None,
    # Object-name prefix inside the bucket. Defaults to `cache/`; multiple
    # deployments can share a single bucket by setting different prefixes
    # (e.g. `cdv-prod/cache/`, `cdv-staging/cache/`).
    "GCS_CACHE_PREFIX": "cache/",
    # GCP project used as the billing/quota project for GCS calls. Required
    # when the runtime auth identity (e.g. end-user ADC from
    # `gcloud auth application-default login`) does not embed a project.
    # Service accounts and Workload Identity bindings carry a project
    # natively, so production deployments often don't need to set this —
    # it's primarily a local-dev / CI nicety.
    "GCS_CACHE_PROJECT": None,
    # Bucket for per-user files (today: personal recipes). Deliberately a
    # separate setting from the cache bucket: a cache is disposable and its
    # bucket carries delete-after-N-days lifecycle rules, while these are
    # the only copy of something a user made. Unset → no server-side store;
    # the SPA keeps personal recipes in localStorage only. It may name the
    # same bucket as the cache if an operator really wants one bucket.
    "GCS_USERDATA_BUCKET": None,
    # Object-name prefix inside the userdata bucket. Layout below it is
    # `<user_id>/<datastack>/<id>.yaml`.
    "GCS_USERDATA_PREFIX": "userdata/",
    # TTL for the longlived-versions marker-file cache (per-pod). 5 minutes
    # is fast enough that an operator marking a new public release sees
    # service-wide effect quickly, and slow enough that the GCS read load
    # from polling stays trivial (one read per pod per datastack per
    # 5 min). The value is the staleness window after a `cdv-warm-cache`
    # mark — values served are always correct; only the choice of L2
    # partition lags.
    "LONGLIVED_VERSIONS_TTL_SECONDS": 300,
    # Safety-net socket timeouts for CAVE. Read `cave.py` for the
    # rationale — these bound the unreachable/black-holed case, not
    # slow-but-alive queries. Mirrored as module-level defaults in
    # `cave.py` (read from the same env vars) because the global
    # session hook there runs at import, before any app exists.
    "CAVE_CONNECT_TIMEOUT_SECONDS": 10,
    "CAVE_READ_TIMEOUT_SECONDS": 300,
    # Per-call GCS HTTP timeout. Consumed directly from the environment
    # by `services/blob_store.py` (which is deliberately Flask-free);
    # listed here so `cdv-check-config` and the env-var docs enumerate it.
    "GCS_TIMEOUT_SECONDS": 60,
    # Request-body ceiling. Every POST body in this API is a list of ids
    # or a small filter spec; 16 MiB is orders of magnitude above the
    # largest legitimate one (a 10k-id lasso is ~200 KB) and stops an
    # unbounded upload from being buffered into a worker thread.
    "MAX_CONTENT_LENGTH_BYTES": 16 * 1024 * 1024,
    # Per-direction partner ceiling on /connectivity. See
    # `services/neuron.py::_apply_partner_cap`. Partner count is
    # data-derived, not caller-controlled, so this is a response-size /
    # client-memory budget rather than an abuse limit. 20000 sits above
    # the realistic range for well-proofread cortical cells (several
    # thousand to low tens of thousands of input partners, mostly a
    # single-synapse tail) so ordinary cells are never truncated and
    # count-based analyses are not silently biased.
    "MAX_PARTNERS": 20000,
    # Byte limit shared by every in-process (L1) cache, in MB; 0 = unlimited.
    # The caches are bounded by entry count, which says nothing about memory:
    # entries run from a few hundred bytes to hundreds of MB. Over the limit,
    # the least-recently-used entry across all caches is evicted. L1 is a
    # front for GCS and CAVE, so that costs a re-read, never data. Size it
    # well under the pod's memory limit — the process needs room besides the
    # caches for the interpreter (~200 MB) and for requests in flight.
    "CACHE_MEMORY_BUDGET_MB": 1024,
}


def _is_truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def configure_app(app: Flask, overrides: dict | None = None) -> None:
    app.config.update(_DEFAULTS)
    for key in _DEFAULTS:
        env_value = os.environ.get(f"CDV_{key}")
        if env_value is not None:
            app.config[key] = _coerce(_DEFAULTS[key], env_value)
    # middle-auth-client and CAVEclient ship with their own `GLOBAL_SERVER`
    # env var (host only, e.g. `global.daf-apis.com`) used for the initial
    # global / datastack-discovery API. Our config historically called the
    # same value `GLOBAL_SERVER_ADDRESS` (with scheme). When operators set
    # `GLOBAL_SERVER` for middle-auth and don't separately set
    # `CDV_GLOBAL_SERVER_ADDRESS`, derive ours from it so the deployment
    # has a single source of truth.
    if os.environ.get("CDV_GLOBAL_SERVER_ADDRESS") is None and os.environ.get(
        "GLOBAL_SERVER"
    ):
        bare = os.environ["GLOBAL_SERVER"].strip()
        # Allow operators to set either `host` or `https://host`; normalize
        # to a full URL.
        if not bare.startswith(("http://", "https://")):
            bare = f"https://{bare}"
        app.config["GLOBAL_SERVER_ADDRESS"] = bare.rstrip("/")
    _reject_middle_auth_disabled()
    if overrides:
        app.config.update(overrides)
    # Flask's own knob, so it must live under its canonical key; the
    # `CDV_MAX_CONTENT_LENGTH_BYTES` alias above is what operators set.
    app.config["MAX_CONTENT_LENGTH"] = int(app.config["MAX_CONTENT_LENGTH_BYTES"])
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)


def _reject_middle_auth_disabled() -> None:
    """Refuse to boot with middle-auth's own `AUTH_DISABLED` escape hatch.

    `middle_auth_client` honours `AUTH_DISABLED=true` by making every
    `@auth_required` a no-op — but it does so silently, and this app
    already has an explicit, greppable dev switch (`CDV_DEV_AUTH_BYPASS`).
    Two independent ways to turn off auth is one too many: an operator who
    sets the middle-auth one (copied from another service's manifest)
    would ship an unauthenticated deployment with nothing in our config
    surface hinting at it. Fail loudly at startup instead.
    """
    if os.environ.get("AUTH_DISABLED", "").strip().lower() != "true":
        return
    if _is_truthy_env("CDV_DEV_AUTH_BYPASS"):
        return
    raise RuntimeError(
        "AUTH_DISABLED=true is set but CDV_DEV_AUTH_BYPASS is not. "
        "middle_auth_client's AUTH_DISABLED switch is not supported by this "
        "app: it disables authentication on every endpoint with no local "
        "signal that it happened. Unset AUTH_DISABLED for a real deployment, "
        "or set CDV_DEV_AUTH_BYPASS=1 if you intended a local dev server."
    )


def _coerce(default, raw: str):
    if isinstance(default, bool):
        return raw.lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, list):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw
