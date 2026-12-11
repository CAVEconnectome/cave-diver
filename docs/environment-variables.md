# Environment Variables

Every runtime knob exposed by the CAVE Diver (CDV) backend. Every
variable in this document is read directly by the application; none are
read by Vite/the frontend (frontend config is baked at `npm run build`
time).

## At-a-glance: what to set

For a **minimum viable** local Docker run:

```bash
docker run --rm -p 8000:8000 \
  -v /host/config:/app/config \
  -e GLOBAL_SERVER=global.daf-apis.com \
  cdv
```

For **production**, additionally set: `CDV_FEATURE_TABLES_BASE_URI`
(GCS), `CDV_CONTENT_BASE_URI` (when dataset recipes are GCS-managed),
`CDV_GCS_CACHE_BUCKET` (L2 cache), and the `PYTHONUNBUFFERED=1` runtime
knob — already baked into the image. No CAVE credential is mounted: the
service holds no identity of its own, and every CAVE query runs under the
requesting user's token. The only credential a deployment needs is a GCS
one (ADC / workload identity) for the L2 cache and catalogs.

For **local development** (no Docker), additionally set:
`CDV_DEV_AUTH_BYPASS=1` and `CDV_PORT=5001` (AirPlay squats on 5000).

## Required at runtime

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `GLOBAL_SERVER` *or* `CDV_GLOBAL_SERVER_ADDRESS` | string (host or URL) | none | CAVE global discovery server. The app cannot resolve any datastack info without it. `GLOBAL_SERVER` accepts a bare host (`global.daf-apis.com`); the `CDV_…` form accepts a full URL (`https://global.daf-apis.com`). Set one or the other — not both. |

Everything else has a default suitable for either local dev or a
plain-vanilla single-pod deployment.

## Networking and process

| Variable | Type | Default | Notes |
|---|---|---|---|
| `CDV_PORT` | int | `8000` (Docker), `5001` (`run_api.py`) | Bind port. Docker image's gunicorn CMD reads this; the dev runner reads this. |
| `CDV_HOST` | string (interface) | `127.0.0.1` | **`run_api.py` only** — gunicorn in the image binds its own address. The dev server binds loopback: `app.run` has no request limits and, in debug, an interactive console, so `0.0.0.0` would put that on every interface of the machine. Widen it deliberately (e.g. inside a container). |
| `CDV_WORKERS` | int | `1` | Gunicorn worker count. **Leave at 1.** The SWR ticket/poll flow is per-process — a ticket minted in worker A isn't visible to worker B, so a poll that lands on the wrong worker reports "no such ticket". The GCS L2 cache covers cross-pod and cross-restart sharing (cold workers promote from L2 in ~30 ms instead of refetching from CAVE), but ticket locality is still per-process. Multi-pod scaling uses sticky-session ingress; within a pod, stay single-worker. |
| `CDV_THREADS` | int | `8` | Per-pod Gunicorn `gthread` concurrency. Scale CPU/memory and pod count around this value; do not substitute additional worker processes. |
| `CDV_TIMEOUT` | int (seconds) | `120` | Gunicorn worker timeout. Sized for cold CAVE fetches on heavily-connected neurons (synapse + cell-type + soma fetches can stack to 30s+ on first request). |
| `CDV_GRACEFUL_TIMEOUT` | int (seconds) | `90` | Gunicorn's graceful worker-shutdown window. The Kubernetes pod termination grace must be longer (the chart defaults to 120s) so the worker-exit hook still has time to stop refreshers and drain pending GCS writes. |
| `CDV_KEEPALIVE` | int (seconds) | `75` | Gunicorn's idle keep-alive on connections from the ingress. Must exceed the proxy's upstream keep-alive (ingress-nginx: 60s); if the app closes an idle connection first, the proxy can reuse it at the same instant and return a 502. |
| `CDV_SPA_DIR` | path | `frontend/dist` (relative to `WORKDIR`) | Where the built React SPA lives. Override if you've built into a non-default path. |
| `CDV_CORS_ORIGINS` | comma-separated list | *(empty — CORS disabled)* | Allowed cross-origin origins for the API. **Empty by default:** the deployed SPA is same-origin (Flask serves `frontend/dist` under the same prefix), so `CORS(...)` is not installed at all unless this is set. A default that echoed a dev origin back with `supports_credentials` was a cookie-theft surface nobody asked for. Local dev sets `CDV_CORS_ORIGINS=http://localhost:5173` only if it wants to bypass the Vite proxy. |
| `CDV_SPELUNKER_URL` | URL | `https://spelunker.cave-explorer.org` | Base URL the backend uses when minting Neuroglancer links. |

## Auth

| Variable | Type | Default | Notes |
|---|---|---|---|
| `CDV_DEV_AUTH_BYPASS` | bool | `false` | Skip middle-auth-client checks on every endpoint. **Never** set this in a production deployment — it bypasses the entire user-auth boundary. Local dev only. Truthy values: `1`, `true`, `yes`, `on`. |
| `GLOBAL_SERVER` | host or URL | unset | Standard middle-auth-client / CAVEclient discovery env var. The app reads it as a fallback for `CDV_GLOBAL_SERVER_ADDRESS` so middle-auth and CDV share one source of truth. |
| `AUTH_DISABLED` | bool | unset | **middle-auth-client's own switch — not supported here.** `AUTH_DISABLED=true` makes every `@auth_required` a silent no-op. Setting it *without* `CDV_DEV_AUTH_BYPASS` **fails startup** with a `RuntimeError`: two independent ways to turn off auth is one too many, and an operator who copied it from another service's manifest would ship an unauthenticated deployment with nothing in CDV's own config surface hinting at it. Unset it for a real deployment, or set `CDV_DEV_AUTH_BYPASS=1` if a local dev server was the intent. |

No service-side CAVE credential exists. Every CAVE query is made with the
requesting user's token, so a deployment mounts no cave-secret and the
app never reads `~/.cloudvolume/secrets/cave-secret.json` — that
CAVEclient fallback is gated to the dev-bypass path, with audit logging
on every use. See `cave_data_viewer/api/cave.py` for the guarantee.

`cdv-warm-cache` writes only the long-lived-versions marker file and
needs GCS ADC alone; it constructs no CAVE client either.

## Configuration directories

The app loads YAML config from a repo-relative `config/` tree (the
`/app/config` bind-mount target inside the Docker image). That candidate
counts only when `config/` exists **and** contains a `datastacks/`
subdirectory — in a wheel install the same relative path resolves to
`<site-packages>/config`, which may belong to some unrelated
distribution. Each sub-area also has an override env var for layering
deployment-specific YAMLs on top.

| Variable | Type | Default | Notes |
|---|---|---|---|
| `CDV_FEATURE_TABLES_BASE_URI` | URI (`file://`, `gs://`) | `file://<repo>/config/` | Base for the feature-table catalog. The loader joins this with `feature_tables/<datastack>/` to find per-datastack feature-table YAMLs. Default points at the repo's `config/`; override with `gs://my-bucket/` to host the catalog in GCS. Trailing slash optional. |
| `CDV_CONTENT_BASE_URI` | URI (`file://`, `gs://`) | unset | Base for deployment-independent dataset content. RecipeRegistry joins this with `recipes/<datastack>/` and overlays those YAMLs on deployment-backed recipes by id. Unset means deployment recipes only. Trailing slash optional. |
| `CDV_DATASTACK_CONFIG_DIR` | dir path | unset | Extra datastack YAMLs. Names the directory that **holds the `<ds>.yaml` files** (`config_minnie/datastacks`, not `config_minnie`). Values here **deep-merge onto** the same-named file under `<repo>/config/datastacks/` — later wins per key, nested mappings merge, lists replace. Useful for ConfigMap injection. |
| `CDV_ALIGNED_VOLUME_CONFIG_DIR` | dir path | unset | Same pattern and same merge semantics, for `aligned_volumes/<av>.yaml`. |
| `CDV_ALLOW_EMPTY_CONFIG` | bool | `false` | Boot with no datastack YAML found anywhere. By default the app **refuses to start** in that state — an empty picker reads to an operator as "the app is broken" rather than "the config mount is missing" — and the error names the directories searched and the env var to set. Set truthy only when an empty picker is genuinely intended. |
| `CDV_RECIPES_CONFIG_DIR` | dir path | unset | Built-in recipes override. Replaces (not merges) the per-datastack list under `<repo>/config/recipes/<ds>/`. |
| `CDV_EXAMPLES_CONFIG_DIR` | dir path | unset | Operator examples override. Same replace-not-merge semantics as recipes. |
| `CDV_LINK_TEMPLATE_DIR` | dir path | unset | Extra `templates/links/*.yaml` (Neuroglancer link templates). Searched after the built-in templates. |
| `CDV_PLOT_TEMPLATE_DIR` | dir path | unset | Extra `templates/plots/*.yaml` (PlotSpec definitions). Searched after the built-in templates. |
| `CDV_DEFAULT_DATASTACK` | string | unset | Initial selection for the SPA picker. Only a hint; the SPA also honors `?ds=` in the URL. |

The image and the wheel ship no bundled YAMLs (see
[Dockerfile](../Dockerfile) preamble) — without a `config/` bind-mount
there is nothing to load, and startup fails unless
`CDV_ALLOW_EMPTY_CONFIG=1`. The repository's `config_minnie/` and
`config_v1dd/` bundles are **examples**: the runtime does not read them
unless `CDV_DATASTACK_CONFIG_DIR` / `CDV_ALIGNED_VOLUME_CONFIG_DIR` point
at their leaf directories. The `CDV_*_CONFIG_DIR` overrides also serve
layered deployment scenarios (K8s ConfigMap-per-datastack) on top of a
base mount.

## GCS storage and L2 cache

The configured bucket persists decoration and synapse-df cache entries, marker
documents, and personal recipes. Cache operations are fail-open; durable
document operations report storage failures to their API or CLI caller. Off by
default; turn on by setting the bucket.

| Variable | Type | Default | Notes |
|---|---|---|---|
| `CDV_GCS_CACHE_BUCKET` | string (bucket name, no `gs://`) | unset | When set, enables the L2 cache and marker documents. ADC supplies auth. Holds nothing a user made; see `CDV_GCS_USERDATA_BUCKET`. |
| `CDV_GCS_CACHE_PREFIX` | string | `cache/` | Object-name prefix inside the bucket. Use distinct prefixes (`cdv-prod/cache/`, `cdv-staging/cache/`) to share one bucket across environments. |
| `CDV_GCS_USERDATA_BUCKET` | string (bucket name, no `gs://`) | unset | Bucket for per-user files (personal recipes), at `<prefix><user_id>/<datastack>/<id>.yaml`. Separate from the cache bucket on purpose: these are the only copy of something a user made, so they must not sit under the cache's delete-after-N-days lifecycle rules. Unset → personal recipes stay in the browser's localStorage. |
| `CDV_GCS_USERDATA_PREFIX` | string | `userdata/` | Object-name prefix inside the userdata bucket. |
| `CDV_GCS_CACHE_PROJECT` | string (GCP project ID) | unset | Billing/quota project for GCS calls. Needed when the runtime auth identity does not embed a project (e.g. end-user ADC from `gcloud auth application-default login`); service accounts and Workload Identity bindings carry a project natively and don't need this. |

Standard Google-library env vars also apply when the L2 cache or a `gs://`
feature-table/recipe catalog is in use: `GOOGLE_APPLICATION_CREDENTIALS` for
service-account keyfile auth, etc. These are read by `google-cloud-storage`
directly, not by CDV.

## Upstream timeouts and request limits

Safety nets, not tuning knobs. Each bounds a failure mode that
otherwise consumes a worker thread indefinitely.

| Variable | Type | Default | Notes |
|---|---|---|---|
| `CDV_CAVE_CONNECT_TIMEOUT_SECONDS` | float (seconds) | `10` | Socket **connect** timeout for every CAVE call. Bounds the unreachable / black-holed host, not a slow-but-alive query. Mirrored as a module-level default in `cave.py` (read from the same env var) because the global session hook there runs at import, before any app exists. |
| `CDV_CAVE_READ_TIMEOUT_SECONDS` | float (seconds) | `300` | Socket **read** timeout for CAVE calls. Deliberately generous: a cold synapse fetch on a heavily-connected neuron legitimately takes tens of seconds. |
| `CDV_GCS_TIMEOUT_SECONDS` | float (seconds) | `60` | Per-call GCS HTTP timeout. Consumed directly from the environment by `services/blob_store.py`, which is deliberately Flask-free. |
| `CDV_GCS_RETRY_DEADLINE_SECONDS` | float (seconds) | `30` | Total wall-clock budget for a GCS call's retries. Also read directly by `services/blob_store.py`. Keeps a flapping bucket from turning one cache read into a multi-minute stall. |
| `CDV_MAX_CONTENT_LENGTH_BYTES` | int (bytes) | `16777216` (16 MiB) | Request-body ceiling, wired into Flask's `MAX_CONTENT_LENGTH`. Every POST body in this API is a list of ids or a small filter spec; a 10k-id lasso is ~200 KB, so this is orders of magnitude above any legitimate one and stops an unbounded upload from being buffered into a worker thread. |
| `CDV_MAX_PARTNERS` | int | `20000` | Per-direction partner ceiling on `/connectivity`. A hub cell's long tail is almost all one-synapse partners nobody scrolls to, and each one costs a decoration lookup and a wire record. See `services/neuron.py::_apply_partner_cap`. |
| `CDV_CACHE_MEMORY_BUDGET_MB` | int (MB) | `1024` | Byte limit shared by every in-process (L1) cache; `0` = unlimited. The caches are otherwise bounded only by entry count, and entries range from bytes to hundreds of MB. Over the limit, the least-recently-used entry across all caches is evicted, which costs a re-read from GCS or CAVE, never data. Set it well below the pod's memory limit: the process needs about 200 MB besides the caches, plus room for requests in flight. Usage is visible under `cache_memory` in `/stats`. |

## Cache TTLs

All optional. Defaults are tuned for a single-pod deployment with
sticky-session ingress; production deployments rarely need to tune
them. All values are in seconds.

| Variable | Default | Notes |
|---|---|---|
| `CDV_CACHE_QUERY_TTL_SECONDS` | `900` (15m) | Soft TTL for `/connectivity` synapse-df query results. |
| `CDV_CACHE_TABLE_META_TTL_SECONDS` | `3600` (1h) | Table-list + version metadata. Cheap upstream calls, but cache rolls quickly so new versions appear within the hour. |
| `CDV_CACHE_UNIQUE_VALUES_TTL_SECONDS` | `604800` (7d) | Distinct-string-values per (datastack, mat_version, table). Materializations are frozen so this is effectively forever; the finite TTL exists only because `cachetools.TTLCache` requires one and bounds memory if many datastacks accumulate. |
| `CDV_CACHE_INFO_TTL_SECONDS` | `86400` (24h) | Per-datastack `info` dict. |
| `CDV_CACHE_SPATIAL_FEATURES_TTL_SECONDS` | `1800` (30m) | Per-partner spatial features (soma_depth, etc.). Invariant for a frozen mat version; live mode short-circuits the cache via the `mat_version="live"` key. |
| `CDV_CACHE_DECORATION_SOFT_TTL_SECONDS` | `14400` (4h) | Soft TTL for materialized decoration tables. |
| `CDV_CACHE_DECORATION_HARD_TTL_SECONDS` | `86400` (24h) | Hard TTL — past this, next caller pays a synchronous fetch. |
| `CDV_CACHE_DECORATION_LIVE_SOFT_TTL_SECONDS` | `300` (5m) | Same, for live-mode decoration reads. |
| `CDV_CACHE_DECORATION_LIVE_HARD_TTL_SECONDS` | `1800` (30m) | Same, hard. |
| `CDV_CACHE_EMBEDDING_MANIFEST_SOFT_TTL_SECONDS` | `300` (5m) | Feature-table catalog freshness window. Lower this when iterating on a `feature_tables/<ds>/` directory; manifest edits propagate within this interval. |
| `CDV_CACHE_EMBEDDING_MANIFEST_HARD_TTL_SECONDS` | `3600` (1h) | Manifest hard TTL. Past this, next caller pays a synchronous fetch and any error surfaces loudly. |
| `CDV_CACHE_RECIPE_CATALOG_SOFT_TTL_SECONDS` | `300` (5m) | Dataset recipe-catalog freshness window. Stale catalogs are served immediately and refreshed in the background. |
| `CDV_CACHE_RECIPE_CATALOG_HARD_TTL_SECONDS` | `86400` (24h) | Maximum age of the last-known-good dataset recipe overlay. Past this, a failed synchronous refresh falls back to deployment recipes. |
| `CDV_DECORATION_REVALIDATION_WORKERS` | `4` | Thread pool size for background SwrCache revalidations. |
| `CDV_CATALOG_REVALIDATION_WORKERS` | `2` | Shared deduplicating worker count for stale feature-table manifests and dataset recipe catalogs. |
| `CDV_LONGLIVED_VERSIONS_TTL_SECONDS` | `300` (5m) | Staleness window for the per-pod long-lived-versions marker-file cache. Lower = operator's `cdv-warm-cache` mark takes effect faster across pods; higher = fewer GCS reads. Served values are always correct; only the choice of L2 partition lags. |

## Type coercion rules

When a `CDV_*` env var is read into `app.config`, the value is coerced
based on the type of the default in `cave_data_viewer/api/config.py`:

| Default type | Coercion |
|---|---|
| `bool` | Truthy on `1`, `true`, `yes`, `on` (case-insensitive); falsy otherwise. |
| `int` | `int(raw)`. Raises if the value isn't an integer literal. |
| `list` | Comma-split, whitespace-trimmed, empty entries dropped. |
| anything else (string, `None`) | Used verbatim. |

So `CDV_CORS_ORIGINS=http://localhost:5173,https://cdv.example.com`
produces `["http://localhost:5173", "https://cdv.example.com"]`.

## Variables read outside `_DEFAULTS`

A handful of env vars are read directly rather than going through the
`_DEFAULTS`-and-coerce mechanism in `config.py`. They are otherwise
identical in spirit but skip the type coercion (all string-valued):

- `CDV_DEV_AUTH_BYPASS` — bool, read with explicit truthy-set check.
- `CDV_FEATURE_TABLES_BASE_URI` — URI string, normalized to end in `/`.
- `CDV_SPA_DIR` — path string.
- `CDV_RECIPES_CONFIG_DIR`, `CDV_EXAMPLES_CONFIG_DIR` — directory paths.
- `CDV_ALLOW_EMPTY_CONFIG` — bool, read at startup by the
  config-presence check.
- `CDV_GCS_TIMEOUT_SECONDS`, `CDV_GCS_RETRY_DEADLINE_SECONDS` — floats,
  read at import by `services/blob_store.py` (deliberately Flask-free).
- `AUTH_DISABLED` — middle-auth-client's own switch; read only to
  **reject** it (see Auth above).
- `CDV_PORT`, `CDV_HOST`, `CDV_WORKERS`, `CDV_THREADS`, `CDV_TIMEOUT`,
  `CDV_GRACEFUL_TIMEOUT`, `CDV_KEEPALIVE` — runtime knobs read by the
  Dockerfile's gunicorn CMD and by `run_api.py` (`CDV_HOST` by
  `run_api.py` alone).

## Worked examples

### Local development (no Docker)

```bash
CDV_DEV_AUTH_BYPASS=1 \
CDV_PORT=5001 \
GLOBAL_SERVER=global.daf-apis.com \
CDV_DATASTACK_CONFIG_DIR=config_minnie/datastacks \
CDV_ALIGNED_VOLUME_CONFIG_DIR=config_minnie/aligned_volumes \
uv run python run_api.py
```

A source checkout ships **no** `config/` directory — the example bundles
`config_minnie/` and `config_v1dd/` are not on any load path unless the
two `CDV_*_CONFIG_DIR` vars point at them (note they name the *leaf*
`datastacks/` / `aligned_volumes/` directories). Without them the picker
is empty and startup fails unless `CDV_ALLOW_EMPTY_CONFIG=1`. Whichever
directories are in play, edits hot-reload — the loader is mtime-keyed,
so no server restart is needed for datastack / aligned-volume YAML
edits.

### Minimum-viable Docker run

```bash
docker run --rm -p 8000:8000 \
  -v /host/config:/app/config \
  -e GLOBAL_SERVER=global.daf-apis.com \
  cdv
```

Host's `/host/config` mirrors the repo's `config/` layout:
`datastacks/`, `aligned_volumes/`, `feature_tables/<ds>/`.

### Production-ish Docker run

```bash
docker run --rm -p 8000:8000 \
  -v /host/config:/app/config \
  -e GLOBAL_SERVER=global.daf-apis.com \
  -e CDV_CORS_ORIGINS=https://cdv.example.com \
  -e CDV_FEATURE_TABLES_BASE_URI=gs://cdv-prod-feature-tables/ \
  -e CDV_GCS_CACHE_BUCKET=cdv-prod-cache \
  -e CDV_GCS_CACHE_PREFIX=cdv-prod/cache/ \
  cdv
```

ADC for GCS auth comes from the service account attached to the pod
(or `GOOGLE_APPLICATION_CREDENTIALS` for a keyfile). That is the only
credential the deployment needs — CAVE auth is per-user, carried on the
request, so nothing is mounted for it.

### K8s ConfigMap injection (overlaid on a base config mount)

```yaml
env:
  - name: GLOBAL_SERVER
    value: global.daf-apis.com
  - name: CDV_DATASTACK_CONFIG_DIR
    value: /etc/cdv/datastacks-overlay
  - name: CDV_FEATURE_TABLES_BASE_URI
    value: gs://cdv-prod-feature-tables/
volumeMounts:
  - name: base-config
    mountPath: /app/config
  - name: ds-overlay
    mountPath: /etc/cdv/datastacks-overlay
```

On a `<ds>.yaml` collision the overlay's keys merge onto the base
document rather than replacing it, so an overlay only has to state what
it changes; datastacks present only in the base mount remain visible. Same pattern works for
`CDV_ALIGNED_VOLUME_CONFIG_DIR`, `CDV_RECIPES_CONFIG_DIR`, etc.

## Build-time only

These are set in the `Dockerfile` (or by uv during the build) and have
no runtime effect:

- `UV_LINK_MODE=copy`, `UV_COMPILE_BYTECODE=1`, `UV_PYTHON_DOWNLOADS=never` —
  uv build-stage knobs.
- `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1` — standard Python
  runtime knobs already baked into the image.
- `PATH` — extended in the runtime stage to put `/app/.venv/bin` first.

Listed here for completeness; you don't override these in deployment.
