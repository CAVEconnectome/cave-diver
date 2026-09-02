# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**CAVE Diver** — a Flask API + React/TypeScript SPA for diving into CAVE (Connectome Annotation Versioning Engine) connectivity. The legacy three-Dash-app layout (`connectivity_table` / `cell_type_table` / `cell_type_connectivity`) was replaced by a single workspace SPA backed by one API service.

- `cave_data_viewer/api/` — Flask backend.
- `frontend/` — Vite + React + TypeScript SPA.

The Python package directory `cave_data_viewer/`, the `CDV_*` env var prefix, and the `cdv-*` script entry points are kept from the prior project name ("CAVE Data Viewer") — `cdv` still maps onto "CAVE Diver" without a rename. The runtime no longer depends on Dash.

## Running

```bash
# Backend. AirPlay squats on port 5000 — use 5001 locally.
# A source checkout ships NO `config/` directory: point the loaders at one
# of the example bundles or the datastack picker is empty (and startup will
# fail once `require_datastack_config` is wired into create_app).
CDV_DEV_AUTH_BYPASS=1 CDV_PORT=5001 \
CDV_DATASTACK_CONFIG_DIR=config_minnie/datastacks \
CDV_ALIGNED_VOLUME_CONFIG_DIR=config_minnie/aligned_volumes \
uv run python run_api.py

# Frontend
cd frontend
npm install
npm run dev      # vite dev server
npm run build    # tsc -b && vite build
```

Both `CDV_*_CONFIG_DIR` vars name the directory that **holds the YAML
files** (`config_minnie/datastacks`), not the bundle root. `config_v1dd/`
is the other checked-in example bundle.

**Path prefix.** The app is served as a "local" CAVE service under a fixed
`/cave-diver` prefix (it deploys at `<local-server-host>/cave-diver`,
alongside the other path-mounted services). This is hardcoded — `URL_PREFIX`
in `api/__init__.py` for the backend (API blueprint + SPA routes), and Vite
`base` / router `basename` / `apiFetch` (all reading `import.meta.env.BASE_URL`)
on the frontend. So locally the SPA is at `http://localhost:5173/cave-diver/`,
the dev API at `http://localhost:5001/cave-diver/`, and health is
`curl localhost:5001/cave-diver/api/v1/healthz`. The Vite dev proxy forwards
`/cave-diver/api/*` to Flask.

`CDV_DEV_AUTH_BYPASS=1` skips middle-auth-client so a local dev environment doesn't need a CAVE token in cookies; production must run without it. Nothing is bundled into the wheel — there is no `_bundled_config/` and no hatchling `force-include`. Config is read from `<repo>/config/` when that directory exists and contains `datastacks/` (source installs; the Docker image's `/app/config` bind-mount target), and from `CDV_DATASTACK_CONFIG_DIR` / `CDV_ALIGNED_VOLUME_CONFIG_DIR` otherwise. The repo ships `config_minnie/` and `config_v1dd/` as example bundles that the runtime does **not** read unless pointed at them.

## Testing

```bash
uv run pytest             # backend — pytest, tests/ directory
cd frontend && npm test   # frontend — Vitest (test:watch for watch mode)
```

Both suites are pure unit tests — no CAVE, network, or GCS access (fake
clients and monkeypatched primitives throughout) — so they run fast and
offline. CI runs the same two commands via `.github/workflows/tests.yml`;
there is intentionally no CI-only test behavior.

Coverage is partial and concentrates on the layers where bugs are subtle
and expensive: the caching / stale-while-revalidate machinery, per-datastack
config loading, and the cell_id↔root_id resolver + recipe adapters that form
the interface between the connectivity (`/neuron`) and feature-explorer
(`/explore`) halves of the app. Feature-level verification is still a
browser pass: start the API + SPA and exercise it against `minnie65_public`.

## Design rules

Project-level rules that aren't obvious from the code. Following them
keeps future changes coherent.

**Persistence.** URLs and saved recipes are the only mechanisms that
carry cross-session continuity *of view state*. The rule is about what
gets restored, not about which storage API is used:

- **Allowed in localStorage — UI-chrome preferences.** Collapsed/expanded
  state, panel widths, copy mode, column visibility. These describe the
  shape of the chrome, not which data is on screen. Current keys:
  `cdv:hidden_cols` / `cdv:shown_cols` (column visibility),
  `cdv:v1:sidebar_collapsed`, `cdv:v1:rail_collapsed`,
  `cdv:v1:explore_rail_width`, `cdv:v1:identity_details_open`,
  `cdv:v1:tablerows_collapsed_buckets`, `cdv:copy_ids_mode`,
  `cdv:recipes_section_open:<ds>:<kind>`.
- **Allowed in localStorage — explicitly-saved user artefacts.** Things
  the user deliberately created and named: personal recipes
  (`cdv:v1:recipes`, write-through to GCS when the server store is on)
  and named selections (`cdv:selections:<ds>:<ft>`).
- **Never auto-restored.** View state — which datastack, root,
  mat_version, filters, decorations, Selection bag — must come from the
  URL or from a recipe the user applied. `cdv:last_ds` is the single
  deliberate exception, and only as a *fallback*: it is consulted when
  the URL carries no valid `?ds=`, never to override one.
- **sessionStorage is for within-tab handoffs** (`cdv:v1:view:*`,
  `cdv:v1:session_recipe:*`, `cdv:v1:pending_apply_extras:*`). Per-tab
  semantics are the point: a new tab starts clean.

Adding a key means deciding which bucket it falls in, and it must be one
of the first three. If it restores view state on a cold load, it doesn't
ship.

**No wire-compat shims.** There are no deployed older-schema clients —
remove vestigial fields, aliases, and "kept for older versions" comments
outright. The reservation entries in `_KNOWN_FIELDS` are the one
exception: a small forward-compat allowlist for fields a future client
might write, not a back-compat shim for old ones.

**Connectivity + feature explorer are co-equal.** The two halves aren't
core-vs-secondary — feature-space identification of cells leads into
connectivity inspection and vice versa. Design the shared bridge cleanly
(seed linking, the cell_id↔root_id resolver, cross-nav), don't isolate
the explorer.

**Identity boundary.** Features are keyed by stable `cell_id`. `root_id`s
appear only at cross-navigation boundaries via
`services/embeddings/resolver.py`. Inside explorer data paths
(`/points`, `/column`, `/distance_to_set`), cell_ids only.

**`/neuron` stays minimal.** New modal / rich-interaction surfaces belong
in `/explore`. `/neuron` gets cross-nav *links* to /explore, not embedded
modes.

**Filter Scope vs Selection.** Distinct concepts: Filter Scope defines
the active set; Selection is a stable bag of cell_ids accumulated by the
user (lasso, table checkboxes, Cell-ID Search). They intersect at render
time. **Filter changes must never destroy the Selection bag.**

**Connectivity metric conventions.** Expose directional in/out primitives
plus the YAML-configured aggregation rules. "Net" is always a sum, never
out-minus-in. Don't invent derived columns.

**Seed-driven derivation.** For synthetic columns derivable from
server-cached data, use a URL seed param + on-demand projection — never a
client-posted value bag.

**Intentional abstractions** (don't flag as premature in reviews):

- The spatial provider protocol (`services/spatial/`) has one concrete
  implementation (`cortex.py`) today, but it's deliberate runway for a
  second, richer provider expected within months.
- `frontend/src/plots/registry.ts`'s `plotRegistry` is intentionally
  empty: every plot today is user-configured via "+ Add plot," but the
  static / column-bound branches in `AnalyticsRail` are kept for future
  "panels that should always mount" (e.g. a fixed cortical-depth plot for
  cortex datastacks).

## When modifying

A grepable index from "I'm touching X" to "read Y first." Each pointer
references a section in this file.

- **`services/decoration.py` / `services/swr.py` / `services/object_store.py`**
  → Caching strategy section. SWR ticket-readiness invariants and the
  late-binding closure rule are easy to break;
  `tests/test_revalidation_closure_binding.py` is the lint-style guard.
- **`services/embeddings/resolver.py`, cell_id↔root_id at any cross-nav**
  → Design rules: Identity boundary. Features stay in cell_id space; only
  the resolver crosses.
- **`frontend/src/tours/adapters/explorerAdapter.ts`, explorer URL state**
  → The `EXPLORER_FIELDS` descriptor table is the source of truth. The
  round-trip tests in `frontend/src/tours/adapters/adapters.test.ts` lock
  the contract.
- **Frontend URL state with 2+ keys**
  → `hooks/useUrlState.ts::useSetUrlParams`. Chained `setSearchParams`
  calls race because react-router v6 reads at call time.
- **`services/neuron.py`, connectivity metric columns**
  → Design rules: Connectivity metric conventions. In/out primitives;
  "net" = sum.
- **`config/datastacks/*.yaml`**
  → Per-datastack YAML config section. `uv run cdv-check-config` validates.
- **Recipe schema (any field on either kind)**
  → `services/recipes.py` (backend storage + caps) and `tours/adapters/`
  (frontend round-trip). Design rule: no wire-compat shims.
- **Anything that looks like dead code in `services/spatial/` or
  `plots/registry.ts`**
  → Design rules: Intentional abstractions. Don't cut.

## Architecture

### Backend: `cave_data_viewer/api/`

`create_app()` in `api/__init__.py` builds a Flask app with:
- `middle_auth_client` decorators (Tourguide-pattern) on every endpoint, except when `CDV_DEV_AUTH_BYPASS=1`
- a custom `NumpyJSONProvider` that handles numpy scalars and `pd.NA` (a `pd.NA → None` rule was added because pandas nullable dtypes leak into JSON otherwise)
- per-pod in-process caches (`api/caches.py`); horizontal scaling expects sticky-session ingress for the synapse cache and the decoration poll tickets (both per-process), with the GCS L2 cache covering cross-pod sharing

Endpoints live in `api/endpoints/`:
- `datastacks.py` — datastack list, info, materialization versions, table list (live → tables only; materialized → tables + views, merged into one list)
- `connectivity.py` — `/connectivity` is the workhorse: returns `partners_in` + `partners_out` joined with optional decoration tables in one call
- `decorations.py` — `/decorations/poll` for stale-while-revalidate ticket completion
- `cell_ids.py` — bidirectional `cell_id ↔ root_id` lookup
- `links.py` — Neuroglancer state generation; reads `templates/links/*.yaml` (one template per link "kind": `inputs`, `outputs`, `connectivity`)
- `plots.py` — server-side Plotly figure generation; reads `templates/plots/*.yaml` (PlotSpec)
- `table_rows.py` — generic table/view paginated reads
- `stats.py` — per-pod cache / executor counters (auth-gated, no upstream calls)

Request ids, the JSON log format, `startup_summary` / `request_timing` /
error log lines, and `/stats` are documented in
[docs/observability.md](docs/observability.md); the core
(`services/observability.py`) is dependency-free and meant to be copied
into other Flask + middle-auth CAVE services.

Services in `api/services/` are the orchestration layer: `neuron.py` builds the connectivity bundle, `decoration.py` glues the SWR cache to the per-table queries, `links.py` materializes Neuroglancer state via `nglui.statebuilder`, `plots.py` resolves a PlotSpec into a Plotly figure JSON.

### Per-datastack YAML config

`<config-root>/datastacks/<datastack>.yaml` overrides synapse columns, aggregation rules, position-column prefix, cell-id lookup tables/views, and the cache-namespace alias. Loaded via `services/datastack_config.py`, which searches the repo-root `config/datastacks/` (only when that `config/` exists *and* has a `datastacks/` subdir — in a wheel install the same relative path lands in `site-packages/`) and then `CDV_DATASTACK_CONFIG_DIR`. **Both are read and deep-merged**, later wins per key, nested mappings merge, lists replace — an override states only what it changes. `CDV_ALIGNED_VOLUME_CONFIG_DIR` works identically for `aligned_volumes/`. Both env vars name the leaf YAML directory, not the bundle root. `startup_config_report()` / `require_datastack_config(allow_empty)` report and enforce what discovery found (`CDV_ALLOW_EMPTY_CONFIG`, default false). Adding a new dataset means dropping a YAML in the datastacks directory.

### Caching strategy (`api/caches.py` + `services/swr.py`)

- Stale-while-revalidate cache keyed by `(ds, mat_version, table)` for decoration data; the API returns stale data immediately + a poll ticket, the SPA polls `/decorations/poll` until fresh.
- Two ticket-readiness invariants worth remembering: (1) **freshness ≠ readiness** — readiness is a timestamp comparison against *what this request served* (`fetched_at > served_fetched_at`), never `freshness == "fresh"` and never a mint-time watermark; a refresh that lands before the ticket is minted (including one an earlier request started, which `RevalidationExecutor.submit` dedups against) must still count as ready. (2) revalidation closures must default-arg-capture all variables they reference, otherwise the cache reassign in the outer scope poisons every in-flight closure (this is the late-binding bug from phase c).
- Poll statuses are `ready` / `in_flight` / `expired` (ticket exists, its refresh never landed inside the deadline) / `unknown` (no such ticket on this pod). Poll reads **L1 only** — it must never turn into a synchronous GCS read — and tickets store a per-root digest of what was served, not the served rows. The SPA polls on a capped backoff and, on any non-`ready` terminal state, marks the bundle `decoration_status: "stale"` *without* invalidating; invalidating there is an amplification loop.
- There is **no background warmer** and no service-side CAVE credential. Every CAVE query runs under the requesting user's token; caches fill from real traffic. `cdv-warm-cache` only marks a mat version long-lived in GCS.
- **Optional GCS L2 cache** (`services/object_store.py` + `services/swr.py:LayeredSwrCache`). When `CDV_GCS_CACHE_BUCKET` is set, the two decoration mat caches (`num_soma_mat`, `table_decorations_mat`) and the synapse-df `query_cache` persist to GCS. Cold pods promote L2 entries to L1 with the **original `fetched_at` preserved** (via `SwrCache.set_with_timestamp`) so freshness still reflects the CAVE query time, not the GCS read time. Synapse L2 uses a separate `dcv_l2_writer` `ThreadPoolExecutor` (not `RevalidationExecutor`) — synapse writes need no app context or per-key dedup. **Sticky-session ingress stays load-bearing** for the decoration poll tickets (per-process: a ticket minted on pod A is invisible to pod B, which answers `unknown`), and is a performance win for the synapse/spatial caches; L2 covers cross-pod *data* sharing, so a pod loss mid-render costs ~30ms × 2 GCS reads instead of multi-second CAVE refetches. Bucket lifecycle rules are owned by the Helm chart, not by this repo, and match `<CDV_GCS_CACHE_PREFIX>default/` (2 days) and `<CDV_GCS_CACHE_PREFIX>longlived/` (730 days). In-app TTL applies only to SWR kinds (via `fetched_at`); immutable kinds have no in-app expiry and rely on the lifecycle rule alone.

### CAVEclient interaction

- Use `make_client_with_token()` / `make_client_anonymous(reason=...)` / `request_client()` from `api/cave.py`. **Never** call `CAVEclient(auth_token=None)` directly — silent fallback to `~/.cloudvolume/secrets/cave-secret.json` is a defense-in-depth hole.
- Live mode and materialized mode are distinct: `qf.live_query(timestamp, ...)` vs `qf.query(...)` are different methods with different signatures. Don't infer mode from `client.materialize.version`; track it via the request's `mat_version` query param.
- Views are unavailable in live mode and have no `live_query`. Enumerate via `get_tables()` / `get_views()`, not `list(client.materialize.tables)` (the latter raises a `TypeError` because the iterator yields ints, not strings).
- `caveclient` and `nglui` move ahead of installed versions — when checking API surface, look at the upstream master, not the installed copy.

### Frontend: `frontend/`

Vite + React 18 + TypeScript + react-router v6 + TanStack Query + TanStack Table v8. `react-plotly.js` + `plotly.js-cartesian-dist-min` are lazy-imported (`PlotPanel.tsx`) so the ~2MB plotly chunk only loads when a user actually views a plot.

Key conventions:
- **URL-first state**: every meaningful selection (`?ds`, `?mv`, `?root`, `?dec`, `?from` for breadcrumb origin, `?viz_<plot_id>` per column-bound plot, `?ct` for cell-type filter on table views) is in the URL. Sharing a link reproduces the view exactly. The `useSetUrlParams()` batch helper in `hooks/useUrlState.ts` is the right tool for two-or-more-key updates — react-router v6's `setSearchParams` reads at *call* time, so chained calls race.
- **Root IDs are strings end-to-end**. They exceed JS Number precision (2^53). The backend serializes them as JSON strings; the SPA never calls `Number()` on a root id.
- **Plot registry**: `frontend/src/plots/registry.ts` is the source of truth for the analytics rail. Adding a plot = appending a `PlotDescriptor` and dropping a YAML in `templates/plots/`. Static and column-bound variants are supported; column-bound plots auto-pick `barSpec` vs `histogramSpec` based on the chosen column's inferred kind.
- **Decoration is a parameter, not a page**. The SPA is one workspace with cross-navigation between tables ↔ neurons ↔ partners; cell-type filtering is a URL parameter, never a separate route.
- **Hidden columns** persist in `localStorage` under `cdv:hidden_cols` (user-hidden) + `cdv:shown_cols` (user-shown overrides for default-hidden columns, used by the Both partner-tab's directional aggregation columns).

### Connectomics-specific design notes

- The **Both** partner tab (unified view with `n_syn_out` + `n_syn_in` columns) is uniquely useful for reciprocal-pair analysis: filter `n_syn_in > 0` AND `n_syn_out > 0` to find reciprocal partners. Don't drop it in favor of the conventional dashboard advice of "keep populations separate" — the empirical workflow argument wins for connectomics.
- For "live" Neuroglancer links, the supervoxel-id-in-annotation-segments trick keeps links correct across proofreading; segment ids that come back from CAVE are root ids, but the chunkedgraph lookup happens in the viewer.

## Versioning

Driven by `bump-my-version` (`uv run bump-my-version`); `pyproject.toml` is the single source of truth, mirrored in `cave_data_viewer/__init__.py`.

```bash
uv run bump-my-version bump patch   # or minor / major; tags + commits
```
