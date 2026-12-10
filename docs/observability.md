# Observability

CAVE tools are hard to debug: a user says "it was slow" or "it broke," and
by the time anyone looks there is nothing to correlate the report to. This
service answers that with three things — a request id on every response,
one structured JSON log line per event, and a `/stats` endpoint for
per-pod cache state.

The core of it (`cave_data_viewer/api/services/observability.py`) is
deliberately dependency-free and carries no cave-diver imports, so it can
be lifted into any other Flask + middle-auth CAVE service. See
[Reusing this in another CAVE service](#reusing-this-in-another-cave-service).

## Request ids

Every response carries an `X-Request-Id` header, and every error body
carries the same value at `details.request_id` — 4xx included, stamped once
in `errors.py::_handle_api_error` rather than at each raise site. The SPA
surfaces it as "Error id: …" on its error banners.

The id is taken from the first present of `X-Request-Id` or
`X-Cloud-Trace-Context` (for the latter, the trace id before the `/`, which
is what GCLB sends), else generated as 12 hex chars. So an id chains across
services and lines up with the GCLB trace in Cloud Logging.

**Finding a user's request.** Given an id the user read off the screen:

```bash
# Cloud Logging
jsonPayload.request_id="0835eb768e2f"

# a plain log file
grep '"request_id": "0835eb768e2f"' app.log
```

That returns the whole story of the request in one filter: the timing line,
any warnings raised along the way, and the traceback if it failed.

## Log lines

One JSON object per line on stdout, with Cloud Logging's `severity` field.
Fields passed via `extra={...}` and via `log_context(...)` are rendered as
**top-level** keys, not stringified into `message` — so
`jsonPayload.stages.synapse_query_post` and `jsonPayload.datastack` are
queryable.

### `startup_summary` — once per process, before any request

```json
{"severity": "INFO", "time": "2026-09-02T03:08:35.006584+00:00", "logger": "cdv.startup", "message": "startup_summary", "service": "cave-diver", "version": "2.2.7", "config": {"datastack_dirs": ["config_minnie/datastacks"], "datastacks": ["minnie65_phase3_v1"], "aligned_volume_dirs": ["config_minnie/aligned_volumes"], "aligned_volumes": ["minnie65_phase3"], "feature_tables_base_uri": "file:///app/config/"}, "l2_cache": "disabled", "dev_auth_bypass": true, "cors_origins": [], "max_partners": 20000, "workers": null, "threads": null}
```

This is the first thing to read on a bad deploy: `config.datastacks` empty
means the config mount is missing (and startup then fails outright unless
`CDV_ALLOW_EMPTY_CONFIG=1`); `l2_cache: "disabled"` on a production pod
means `CDV_GCS_CACHE_BUCKET` did not reach the container;
`dev_auth_bypass: true` in production is an incident.

### `request_timing` — once per request, from the `after_request` hook

```json
{"severity": "INFO", "time": "2026-09-02T03:08:56.460027+00:00", "logger": "cdv.timing", "message": "request_timing", "service": "cave-diver", "request_id": "3ecb617e6e2d", "endpoint": "/cave-diver/api/v1/neuron/864691135474648896/connectivity", "method": "POST", "status": 200, "total_ms": 4820.1, "cave_ms": 4310.6, "cache_l2_ms": 62.4, "processing_ms": 447.1, "stages": {"synapse_query[post]": 2210.4, "synapse_query[pre]": 2100.2, "endpoint_setup": 118.9}, "datastack": "minnie65_public", "mat_version": 1300, "live": false, "root_id": "864691135474648896", "user_id": 4127, "ticket_minted": true}
```

The `cave_ms` / `cache_l2_ms` / `processing_ms` split answers "where did the
time go"; the context fields — bound at handler entry by
`endpoints/_helpers.py::bind_request_context` — answer "for whom, on what."

**Stage naming is load-bearing.** `cave_ms` is the sum of the stages that
represent upstream CAVE work, and `processing_ms` is the *residual*
(`total - cave - l2`). So an unclassified CAVE call doesn't merely go
missing from `cave_ms` — it is positively reported as in-process compute.
The classifier therefore keys off a convention rather than a list: **a
stage whose base name ends in `_query` is a CAVE round-trip.** Name a new
one `<thing>_query` and it is attributed correctly for free. Two
qualifications:

- `_CAVE_STAGE_EXTRA` in `services/timing.py` carries round-trips that
  aren't shaped like a query — currently `cave_client_init`, the
  CAVEclient construction handshake, which is the single largest
  attributable cost on a cold request.
- Stages containing `_l1_hit` / `_l2_hit` / `cache_hit` are cache-lookup
  latency and are excluded even though they share a prefix word; `_l2_hit`
  rolls into `cache_l2_ms` instead. The two rollups are disjoint.

Enclosing stages (`endpoint_setup`, `plot_endpoint_setup`) deliberately do
*not* follow the convention: they wrap `cave_client_init` plus config
loading, so classifying them too would double-count the same wall time.
`tests/test_timing_rollup.py` pins all of this.
`ticket_minted` means the request was served **stale** decorations and a
background refresh is running: a different story from a request that
actually paid the CAVE round-trip. `user_id` is the numeric middle-auth id,
never an email.

### `unhandled_exception` — a 500 that escaped every handler

```json
{"severity": "ERROR", "time": "2026-09-02T03:09:11.882014+00:00", "logger": "cdv.errors", "message": "unhandled_exception", "service": "cave-diver", "request_id": "9d1c40b7ee52", "method": "POST", "path": "/cave-diver/api/v1/datastacks/minnie65_public/neuron/8646.../connectivity", "exception": "Traceback (most recent call last):\n  File ...\nValueError: ..."}
```

The client gets only the request id — unhandled exception text routinely
carries internal hostnames and query fragments. The traceback is here,
under the same id.

### `upstream_unavailable` — CAVE or GCS is down, not us

```json
{"severity": "WARNING", "time": "2026-09-02T03:09:20.104881+00:00", "logger": "cdv.upstream", "message": "upstream_unavailable", "service": "cave-diver", "request_id": "9d1c40b7ee52", "upstream_service": "cave", "reason": "ConnectionError"}
```

WARNING rather than ERROR: an outage upstream is not this service
misbehaving. The matching response is a `503 upstream_unavailable` carrying
`details.service`, which the SPA renders as its own banner instead of a
generic error.

Other WARNING lines worth alerting on, all carrying the request id:
`decoration_cold_fetch_timeout` (a decoration fetch blew its 300s budget
and that column rendered blank), `l2_write_dropped` (the bounded L2 writer
shed a write — GCS is slow or the queue is saturated), and `api_error` for
any explicitly-raised `ApiError`. `api_error` is ERROR for 5xx and WARNING
for 4xx: a 4xx is not a service fault, but it still needs a line — a filter
predicate the SPA keeps re-sending as a 422 is otherwise invisible here,
leaving only a bare status code in the access log with no way to recover
the reason.

## `/stats`

`GET /cave-diver/api/v1/stats`, auth-gated, no CAVE or GCS calls — every
number is a counter already maintained on the hot path. Per-pod and reset
on restart, so under horizontal scaling one scrape describes one worker.

```json
{
  "version": "2.2.7",
  "uptime_s": 14.9,
  "caches": {
    "synapse": {"entries": 0, "maxsize": 4096, "bytes": 0,
                "budget_evictions": 0, "hits_l1": 0, "hits_l2": 0,
                "misses": 0, "sets": 0, "l2_writes": 0, "l2_write_drops": 0,
                "single_flight_waits": 0},
    "decoration_table_mat": { "...same keys..." }
  },
  "cache_memory": {"limit_bytes": 1073741824, "used_bytes": 0, "evictions": 0},
  "revalidators": {
    "catalog":    {"in_flight": 0, "submitted": 0, "failed": 0},
    "decoration": {"in_flight": 0, "submitted": 0, "failed": 0}
  },
  "l2_writer": null,
  "tickets": 0,
  "cold_fetch_pool": {"max_workers": 8, "threads": 0, "queue_depth": 0, "shutdown": false}
}
```

Every cache renders with the same keys, whether or not it has an L2
layer (an L1-only cache reports structural zeros) — so a dashboard needs no
per-cache branching. `caches` is built by sweeping `app.extensions` for
`dcv_*` entries with a callable `stats()`, plus the four caches the
decoration service owns as attributes; a new `dcv_*_cache` extension
appears without touching the endpoint.

`cache_memory` is the byte limit shared by every in-process cache
(`CDV_CACHE_MEMORY_BUDGET_MB`) and how full it is. `bytes` per cache is an
estimate (large containers are sampled), biased toward over-counting.
`budget_evictions` counts entries a cache lost to the shared limit rather
than to its own entry count; a steadily climbing `cache_memory.evictions`
with a low L1 hit rate means the budget is smaller than the working set.

What to read:

- **`hits_l1: 0` with high `misses`** on a slow pod — it is cold and paying
  CAVE round-trips. Expected right after a deploy; suspicious hours later.
- **`l2_write_drops` climbing** — the bounded L2 writer is shedding work
  because GCS is slow. Cache entries are being lost, so cold reads persist.
- **`l2_writer: null`** — no `CDV_GCS_CACHE_BUCKET`; the L2 cache is off.
- **`revalidators.decoration.failed` climbing** — background refreshes are
  erroring, so decorations will keep being served stale until hard TTL.
- **`tickets`** — outstanding stale-while-revalidate poll tickets.
- **`single_flight_waits`** — followers that waited on another request's
  fetch instead of duplicating it. Rising is good; it is work avoided.

## Reusing this in another CAVE service

`services/observability.py` imports nothing but the standard library and
`flask`, and nothing from this project. Three steps:

1. Copy the file into that service's package.
2. Call `init_observability(app, service_name="tourguide")` in the app
   factory, before any other `before_request` hook.
3. Call `log_context(datastack=..., user_id=...)` at handler entry.

API surface:

| Function | Purpose |
| --- | --- |
| `init_observability(app, *, service_name, header_names=("X-Request-Id", "X-Cloud-Trace-Context"))` | Assigns/echoes the request id, installs the JSON handler + context filter on the root logger (idempotent). |
| `current_request_id() -> str \| None` | This request's id; `None` outside a request. |
| `new_request_id() -> str` | A fresh 12-hex-char id. |
| `log_context(**fields)` | Merge fields into the request's ambient log context. No-op outside a request; `None` values are dropped. |
| `get_log_context() -> dict` | Read that context back. |
| `JsonFormatter(service=...)` | The formatter, if you want it on a handler of your own. |
| `RequestContextFilter(service=...)` | The filter, likewise. |

The handler lives on the **root** logger, which is process-wide: one JSON
handler and one `service` name per process, whichever app initialized
first. A second `init_observability` call is a no-op rather than a second
handler, and a host that already installed its own marked JSON handler
keeps it (only the context filter is added). Existing plain
`logging.basicConfig()` stream handlers are removed to avoid double output;
handler *subclasses* (pytest's capture handler, and most host handlers) are
left alone.
