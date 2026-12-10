// Types mirror the JSON shapes returned by the Flask backend.

export interface ApiError {
  code: string;
  message: string;
  hint?: string | null;
  details?: Record<string, unknown>;
}

export interface DatastackInfo {
  datastack: string;
  aligned_volume: { name?: string; description?: string; image_source?: string };
  viewer_site: string | null;
  soma_table: string | null;
  synapse_table: string | null;
  voxel_resolution: [number, number, number] | null;
  live_mode: boolean;
}

export interface DatastacksListResponse {
  datastacks: string[];
}

export interface CellIdLookupResponse {
  // Either or both keys are populated; entries map to null on no match.
  cell_to_root: Record<string, string | null>;
  root_to_cell: Record<string, string | null>;
}

export interface VersionMetadata {
  version: number;
  expires_on: string | null;
  valid: boolean;
}

export interface VersionsResponse {
  versions: VersionMetadata[];
}

export interface TableListItem {
  name: string;
  kind: "table" | "view";
  /** Free-text description from CAVE table metadata. Long; the SPA truncates
   *  with a "show more" toggle. Null when the metadata endpoint had nothing
   *  for this table — happens for views (no batch view-metadata endpoint),
   *  or when the upstream metadata fetch failed. */
  description?: string | null;
  /** Annotation schema, e.g. "synapse", "cell_type_local", "cell_type_reference",
   *  "bound_tag". Useful as a chip — the user can scan for the kind of table
   *  they're after without reading every name. */
  schema_type?: string | null;
  /** When set, this is a reference table that points its `target_id` at rows
   *  in `reference_table`. Surfaced as a small "→ <table>" badge in the UI. */
  reference_table?: string | null;
  /** Voxel resolution in nm/voxel for this table's points. Mostly informative;
   *  shown compactly as "4×4×40 nm" in the card detail row. */
  voxel_resolution?: [number, number, number] | null;
  /** Row count on the materialized version we queried metadata against.
   *  Null when CAVE didn't populate `valid_row_count` for this table. */
  row_count?: number | null;
  /** False when the table / view may not be attached as a decoration: it
   *  is on the datastack YAML's `decoration_disallow` list or is the
   *  datastack's synapse table (a decoration fetches the whole table).
   *  Still browsable. Decoration pickers filter on `isDecoratable`. */
  decoratable?: boolean;
}

export interface TablesResponse {
  tables: TableListItem[];
  /** Mirrors the requested mode: `null` for live, integer for a specific
   *  materialization. The SPA's "tables (live)" / "v<N>" label keys off this. */
  mat_version: number | null;
  /** The version actually used to fetch the names + metadata. In live mode
   *  this resolves to the latest valid materialized version (CAVE doesn't
   *  expose a stable live table set). Lets the SPA disclose "live, showing
   *  v<N>" when it wants to without having to re-run the version lookup. */
  effective_mat_version: number | null;
}

/** Full distinct-string-values dict for a table, returned by the
 *  `/datastacks/<ds>/tables/<table>/values` endpoint. Maps each string-typed
 *  column to its complete universe of values across the entire table —
 *  not just the loaded slice — so category filter dropdowns surface every
 *  selectable choice even when the table is too large to load in full. */
export interface TableUniqueValuesResponse {
  table: string;
  values: Record<string, string[]>;
}

/** Per-attached-table merge outcome.
 *
 *  `rows_matched` / `rows_unmatched` are the join-coverage disclosure:
 *  without them a blank merged cell is ambiguous between "this root has no
 *  record in that table" and "this root isn't in this materialization." */
export interface DecorationTableStatus {
  name: string;
  status: "fresh" | "stale" | "unavailable";
  columns: string[];
  rows_matched?: number;
  rows_unmatched?: number;
  /** Rows **in this view** whose root has several conflicting entries in
   *  the attached table, so no single value can be shown. They merge to a
   *  blank cell, and without this count a blank is indistinguishable from
   *  "this cell genuinely has no annotation" — different facts, same
   *  symptom, different remedies. Included in `rows_unmatched`. */
  rows_ambiguous?: number;
  /** A few offending root ids from this view, for an "e.g. …". */
  ambiguous_sample?: string[];
  /** The same defect measured over the whole attached table, for auditing
   *  the table rather than this view. Usually much larger. */
  ambiguous_roots_in_table?: number;
}

/** Decoration-merge report, present only when `?dec=` was non-empty. */
/** One merged-column predicate, echoed back as applied. */
export interface DecorationFilter {
  table: string;
  column: string;
  op: string;
  value: string | null;
}

export interface TableRowsDecorations {
  /** The base-table root_id column the snapshots were joined on. */
  join_column: string;
  /** Dtype of that column. A float dtype means root ids past 2^53 were
   *  already lossy upstream — surfaced, not fixable here. */
  join_column_dtype: string;
  /** Concrete materialization the snapshots came from. In live mode this is
   *  the substituted latest version, so merged values can lag a very
   *  recent edit; `rows_unmatched` is the companion signal. */
  mat_version_used: number | string;
  /** Rollup: `degraded` if any table failed to load, else `stale` if any is
   *  stale, else `fresh`. */
  status: "fresh" | "stale" | "degraded";
  tables: DecorationTableStatus[];
  /** The predicates that actually ran (disabled `~` clauses excluded). */
  filters?: DecorationFilter[];
}

export interface TableRowsResponse {
  datastack: string;
  table: string;
  is_view: boolean;
  offset: number;
  limit: number;
  filters: Record<string, unknown>;
  /** Rows the base (SQL-side) query returned, before any merge. This is what
   *  `limit_hit` is computed from, and it stays the honest denominator once
   *  post-merge filtering is applied. */
  scanned_count?: number;
  row_count: number;
  /** True when the base scan was capped at `limit` and matching rows beyond
   *  the cap may exist. Derived server-side from `scanned_count >= limit`,
   *  NOT from `row_count` — a merged-column predicate runs after the cap,
   *  so `row_count` would read as "complete" over a truncated scan. The SPA
   *  flips into "server mode" filter dispatch on this signal and shows a
   *  partial-results disclosure. */
  limit_hit: boolean;
  /** True when at least one merged-column predicate (`?dec_filter=`) ran.
   *  With this set, `row_count` is not even a lower bound on the base
   *  filter's total matches — see `completenessFor`. */
  post_merge_filtered?: boolean;
  columns: string[];
  rows: Record<string, unknown>[];
  /** Groups for the attached tables' columns only — base-table columns are
   *  bucketed client-side by `columnOrder.ts`. */
  column_groups?: ColumnGroup[];
  decorations?: TableRowsDecorations;
  decoration_revalidation?: DecorationRevalidation | null;
  decoration_status?: "stale" | "fresh";
}

// Note on root_id: int64 CAVE root ids exceed JS Number precision (float64,
// safe up to 2^53). The backend serializes them as JSON strings and the SPA
// keeps them as strings throughout — never call Number() on a root id.
export interface PartnerRecord {
  root_id: string;
  // Optional because the unified Both-tab row schema replaces this with a pair
  // of `n_syn_in` / `n_syn_out` columns; directional-tab rows always carry it.
  num_syn?: number;
  num_soma?: number;
  cell_id?: string | null;  // present only when num_soma == 1 (unique nucleus)
  // Per-row datastack tag. Always present on Feature Explorer cell rows
  // (the loader fills it with the request's ds when the parquet doesn't
  // already declare it); absent on /neuron partner rows, which are
  // single-ds by construction. Cross-nav prefers row.source_ds when
  // present, falling back to the URL's ?ds.
  source_ds?: string;
  // Annotation-table columns land as `<table>.<col>` (e.g.
  // `cell_type_multifeature_combo.cell_type`); aggregation columns from
  // `synapse_aggregation_rules` are bare. The index signature covers both.
  [k: string]: unknown;
}

export interface ConnectivitySummary {
  num_partners_in: number | null;
  num_partners_out: number | null;
  num_syn_in: number;
  num_syn_out: number;
  num_soma: number;
  soma_pt_position: [number, number, number] | null;
}

/**
 * One logical group of partner-record columns. The frontend renders these as
 * a two-row header: top row is the group `name` spanning its `columns`, bottom
 * row is the bare column header (last segment after the dot in dotted names).
 *
 * `kind`:
 *   "intrinsic" — root_id
 *   "synapse"   — num_syn + aggregation rules
 *   "soma"      — num_soma + cell_id
 *   "table"     — an annotation table (cell-type, status, free-form);
 *                  columns are dotted keys (`<table>.<col>`)
 */
export interface ColumnGroup {
  name: string;
  /** ``synthetic`` is client-synthesized (e.g. the Feature Explorer's
   *  ``__distance`` column injected after a selection-growth probe);
   *  the backend never emits it. The other kinds come from the
   *  connectivity / cells endpoints. */
  kind: "intrinsic" | "synapse" | "soma" | "table" | "synthetic";
  columns: string[];
}

/** SWR revalidation ticket. The server served stale decoration values and
 *  queued a background refresh; the SPA polls `poll_url` until the refresh
 *  lands, then merges the deltas in place.
 *
 *  Emitted by `/connectivity` and by the table browser's `/rows` when
 *  merged-column filtering is inactive — under an active post-merge filter
 *  a delta can flip a filtered value such that a served row no longer
 *  matches, and a row that now matches was never sent, so the server
 *  declines to mint a ticket and reports `decoration_status: "stale"`
 *  instead. */
export interface DecorationRevalidation {
  ticket_id: string;
  pending_root_ids: string[];
  poll_url: string;
}

/** Payload shape the decoration-revalidation poll can operate on. Both the
 *  connectivity bundle and the table-rows response satisfy it.
 *
 *  `decoration_revalidation` tolerates `undefined` as well as `null`: the
 *  connectivity bundle always carries the field, but `/rows` omits it
 *  entirely when no tables are attached (there is nothing to revalidate).
 *  Both mean "no ticket". */
export interface DecorationRevalidatable {
  decoration_revalidation?: DecorationRevalidation | null;
  decoration_status?: "stale" | "fresh";
}

export interface ConnectivityBundle {
  datastack: string;
  root_id: string;
  version_used: number | "live";
  timestamp_used: string | null;
  synapse_table: string;
  soma_table: string | null;
  partners_in?: PartnerRecord[];
  partners_out?: PartnerRecord[];
  /** The queried cell itself, shaped as a single partner-style record so
   *  the SPA's "Cell" tab can reuse the same column-rendering machinery
   *  as the partner tabs. Holds intrinsic + cell-type + decoration +
   *  spatial annotations; synapse-group fields don't apply (per-edge
   *  stats are per-partner by construction). */
  root_record?: PartnerRecord;
  summary?: ConnectivitySummary;
  synapse_columns_meta: {
    aggregation_rules: { name: string; column: string; agg: string }[];
    synapse_table: string;
  };
  column_groups: ColumnGroup[];
  decoration_revalidation: DecorationRevalidation | null;
  /** `"fresh"` — decoration values are current. `"stale"` — the displayed
   *  decoration values are stale-of-unknown-age but otherwise valid.
   *
   *  Written from two places, with the same meaning either way: the server
   *  may stamp it on the bundle, and the client's decoration-revalidation
   *  poll sets `"stale"` when it gives up (attempt cap, `expired`, or
   *  `unknown` ticket). Absent when neither has an opinion. Purely
   *  advisory: it drives a subtle "may be stale" indicator, never a reason
   *  to block rendering. */
  decoration_status?: "stale" | "fresh";
  /** Set when the backend translated a stale root_id via
   *  `chunkedgraph.suggest_latest_root` because synapse queries on the
   *  original root returned empty. Both directions empty is a strong
   *  signal that proofreading edited the cell since the URL was minted;
   *  the backend silently retries with the suggested current root and
   *  surfaces the swap so the SPA can update `?root=` and notify the
   *  user. `original` and `current` are stringified int64 root_ids
   *  (same convention as `root_id` itself). `reason` is a short
   *  machine-readable tag for logs / future-feature dispatch. */
  root_id_updated?: {
    original: string;
    current: string;
    reason: string;
  };
  /** SpatialProvider-facing metadata: axis-role mapping, per-column label
   *  overrides, supported summary kinds. Drives the SPA's depth-axis
   *  treatment and label rendering without hardcoding cortex column
   *  names — a thalamus provider that emits `dist_from_center` instead
   *  of `soma_depth` plumbs through here. Always present; an empty-
   *  shape object for null-provider datastacks. */
  spatial_meta: SpatialMeta;
  /** Set when the backend capped the partner lists. `max_partners` is
   *  the per-direction cap applied (partners are kept in descending
   *  synapse-count order, so what survives is the top of each list) and
   *  the two flags say which direction actually hit it. Absent when no
   *  cap was configured or none was reached — the SPA treats absence as
   *  "everything is here". Counting how many were dropped needs
   *  `summary.num_partners_in` / `_out`, which are the pre-cap totals
   *  when the backend can supply them and null otherwise. */
  partner_cap?: {
    max_partners: number;
    truncated_in: boolean;
    truncated_out: boolean;
  };
  /** Per-cell summary visualizations emitted by the spatial provider.
   *  Empty list when the provider has no panels for this cell (e.g.
   *  cortex with no synapses, or a null provider). The SPA dispatches
   *  on `kind` to a registered renderer. */
  summary_panels: SummaryPanel[];
}

export interface SpatialMeta {
  /** Provider name — `"cortex"` / `"null"` / future `"thalamus"`. Mainly
   *  for debugging; the SPA shouldn't branch on it. */
  provider: string;
  /** Axis-role → column-name mapping. Cortex publishes `depth`,
   *  `tangential_x`, `tangential_z`; other providers fill in their own
   *  set. Use to look up "which column is the depth axis on this
   *  datastack" without grepping for `soma_depth`. */
  axes: Record<string, { column: string; label: string }>;
  /** Column-name → role tag, including unifier `_in` / `_out` variants
   *  of per-direction features. Drives `isCellPositionColumn` (a column
   *  with role `depth` or `tangential` is a valid cell-marker axis) and
   *  any future axis-aware affordances. Roles: `depth` / `tangential` /
   *  `radial` / `distance` / `other`. */
  column_roles: Record<string, string>;
  /** Provider-emitted column label overrides. Cortex uses this to rename
   *  `radial_dist_root_soma` → `radial_dist` for table headers. Layered
   *  on top of the SPA's anatomy-independent renames in
   *  `tableColumns.tsx::DISPLAY_NAME_OVERRIDES`. */
  label_overrides: Record<string, string>;
  /** Summary-panel kinds the provider declares it could emit (whether
   *  or not data is present for a given cell). The actual data lives
   *  on `summary_panels`; this list drives "which presets show in the
   *  '+ Add plot' menu" for summary kinds. */
  summary_kinds: string[];
  /** Cortex-only echo of the datastack's depth-axis config. Other
   *  providers leave these absent. */
  depth_range?: [number, number] | null;
  layer_boundaries?: number[] | null;
  layer_names?: string[] | null;
}

export interface SummaryPanel {
  kind: string;
  /** Renderer-specific payload. The SPA's per-kind renderer narrows
   *  this to a typed shape (e.g. `SynapseDepthProfileData` for
   *  `kind === "synapse_depth_profile"`). */
  data: Record<string, unknown>;
}

export interface SynapseDepthProfileData {
  bin_edges: number[];
  counts_in: number[];
  counts_out: number[];
  depth_axis_name: string;
  depth_range: [number, number] | null;
  layer_boundaries: number[] | null;
  layer_names: string[] | null;
}

export interface LinkResponse {
  url: string;
  shortened: boolean;
  /** Set when the backend had to down-sample the synapse annotations to
   *  keep the Neuroglancer state under its size limit. The link still
   *  works, but the synapse layer shows a sample rather than every
   *  annotation — worth telling the user before they read a density off
   *  it. `annotations_total` is the pre-sample count. */
  annotations_truncated?: boolean;
  annotations_total?: number;
}

/**
 * Operator-curated tour entries (examples + recipes) loaded by the landing
 * page and the sidebar Recipes widget. Mirrors the YAML schema in
 * `services/datastack_config.py` (TourBase / Example / Recipe).
 *
 * Bindings are JSON-stringified into the SPA's `?viz_<id>=` URL key
 * verbatim; field names match the backend wire contract.
 */
export interface TourPlotBindings {
  x?: string | null;
  y?: string | null;
  hue?: string | null;
  size?: string | null;
  weight?: string | null;
  scope?: string | null;
  show_cell_depth?: boolean | null;
}

export interface TourPlot {
  /** Author-facing label (for diff readability). The SPA generates fresh
   *  panel ids on apply so opening the same tour twice doesn't collide. */
  id?: string | null;
  /** Summary panel kind (e.g. "synapse_depth_profile"). Mutually exclusive
   *  with `bindings`; if both are set the SPA prefers `summary_kind`. */
  summary_kind?: string | null;
  bindings?: TourPlotBindings | null;
  /** When true, this panel opts out of the tour's `cells:` filter. The SPA
   *  collects matching panel ids into the `?unfilter=` URL key at apply
   *  time. Defaults to false. */
  unfiltered?: boolean | null;
}

/** Common shape for connectivity Examples and Recipes. Explorer recipes
 *  do NOT extend this — they have a different field set entirely. */
export interface TourBase {
  id: string;
  title: string;
  description?: string | null;
  // Array fields are OPTIONAL because built-in recipes loaded from the
  // RecipeRegistry are raw YAML dicts — a YAML that simply omits
  // `hide:` / `show:` / `coll:` / `plots:` / `decoration_tables:` arrives
  // with the keys absent rather than as empty arrays. Consumers must
  // default to `[]` defensively (see urlMint.ts::applyTourConfigToParams).
  decoration_tables?: string[];
  plots?: TourPlot[];
  /** Raw `?cells=` URL value. Shape: `<table>.<col>:<op>:<val>[,...]`. */
  cells?: string | null;
  hide?: string[];
  show?: string[];
  coll?: string[];
  /** Body schema version. Server stamps `1` if absent on PUT; future
   *  schema changes use this for negotiation. See
   *  `cave_data_viewer/api/services/recipes.py`. */
  version?: number;
  /** Reserved for a future organization/search-labels feature. */
  tags?: string[];
  /** Server-stamped at PUT time. */
  saved_at?: string;
}

export interface ExamplePinning {
  mv: number;
  root?: string; // required iff kind is "connectivity"
}

export interface ConnectivityExample {
  kind: "connectivity";
  version: number;
  id: string;
  title: string;
  summary: string;
  full_text?: string;
  thumbnail?: string;
  pinned: ExamplePinning;
  // Connectivity recipe-body fields (same as ConnectivityRecipe minus `kind`):
  description?: string;
  decoration_tables?: string[];
  plots?: TourPlot[];
  cells?: string;
  hide?: string[];
  show?: string[];
  coll?: string[];
}

export interface ExplorerExample {
  kind: "explorer";
  version: number;
  id: string;
  title: string;
  summary: string;
  full_text?: string;
  thumbnail?: string;
  pinned: ExamplePinning;
  explorer: ExplorerState;
}

export type Example = ConnectivityExample | ExplorerExample;

export interface ExamplesListResponse {
  items: Example[];
  hidden_count: number;
}

/** Discriminator value for the Recipe union. New kinds get added here
 *  alongside the backend `ALLOWED_KINDS` in services/recipes.py. */
export type RecipeKind = "connectivity" | "explorer" | "tables";

/** Connectivity-shape recipe — the original /neuron overlay. */
export interface ConnectivityRecipe extends TourBase {
  kind: "connectivity";
}

/** /explore workspace state captured for save/restore. Mirrors the
 *  backend `ExplorerState` in `services/datastack_config.py`. Most
 *  fields round-trip the explorer URL params one-for-one; `selection`
 *  is the cell_id bag that can't fit in the URL and lives only in the
 *  recipe payload. */
export interface ExplorerState {
  /** Feature-table id (also the `?ft=` URL key). */
  ft?: string | null;
  /** Embedding id within the feature table (`?emb=`). */
  emb?: string | null;
  /** Shared with connectivity — same URL keys, same meaning. */
  decoration_tables?: string[];
  cells?: string | null;
  scope_mode?: "ghost" | "hide" | null;
  sel_filters?: string[];
  x?: string | null;
  y?: string | null;
  color?: string | null;
  size?: string | null;
  cmap?: string | null;
  color_min?: number | null;
  color_max?: number | null;
  color_center?: number | null;
  size_min?: number | null;
  size_max?: number | null;
  size_data_min?: number | null;
  size_data_max?: number | null;
  growth_space?: string | null;
  growth_variance?: number | null;
  growth_reduction?: string | null;
  growth_threshold?: number | null;
  growth_features?: string[];
  growth_topn?: number | null;
  /** The cell_id Selection bag. Capped at 100,000 entries server-side
   *  (see _EXPLORER_FIELD_LIMITS); the YAML upload path is the escape
   *  hatch for anything larger. */
  selection?: string[];
}

export interface ExplorerRecipe {
  id: string;
  title: string;
  description?: string | null;
  kind: "explorer";
  explorer: ExplorerState;
  version?: number;
  tags?: string[];
  saved_at?: string;
}

/** `/tables/:name` view state captured for save/restore. Mirrors the
 *  backend `TablesState` in `services/datastack_config.py`; the
 *  `TABLES_FIELDS` descriptor table in `tours/adapters/tablesAdapter.ts`
 *  is the source of truth for how each field maps onto the URL. */
export interface TablesState {
  /** Base table or view. A PATH SEGMENT (`/tables/<table>`), not a query
   *  param — so it is part of the recipe's identity rather than its
   *  overlay, and it is required. */
  table: string;
  /** Attached decoration tables (`?dec=`). Shared key and encoding with
   *  /neuron and /explore. */
  decoration_tables?: string[];
  /** Merged-column predicates (`?dec_filter=`) in the shared
   *  `<table>.<col>:<op>:<val>` clause grammar. Applied server-side after
   *  the merge — distinct from `filters`, which are base-table columns
   *  pushed to CAVE before the row cap. */
  dec_filter?: string | null;
  /** Base-table filters as raw URL grammar entries
   *  (`<col>=<value>`, `<col>__gte=<value>`), mirroring
   *  `ConnectivityRecipe.cells` being a raw URL value. Stored de-prefixed:
   *  the `f_` prefix is a URL detail, re-added on apply. */
  filters?: string[];
  /** `<col>:asc|desc` entries (`?sort=`). Client-side sort over the
   *  loaded slice — `TableQuery` has no ORDER BY. */
  sort?: string[];
  /** Collapsed header groups (`?coll=`): bucket names and attached-table
   *  names. */
  coll?: string[];
  /** Row cap (`?limit=`). */
  limit?: number | null;
}

export interface TablesRecipe {
  id: string;
  title: string;
  description?: string | null;
  kind: "tables";
  tables: TablesState;
  version?: number;
  tags?: string[];
  saved_at?: string;
}

/** Discriminated union over `kind`. All recipe consumers dispatch on
 *  `recipe.kind` to pick the right adapter (see tours/adapters/). */
export type Recipe = ConnectivityRecipe | ExplorerRecipe | TablesRecipe;

export interface ToursResponse {
  datastack: string;
  recipes: Recipe[];
  /** Server-reported count of saved recipes the user has on disk that
   *  were skipped because they lack a recognized `kind`. Surfaced as a
   *  banner on the landing page so the user understands why some
   *  previously-saved items aren't showing up. Only populated on the
   *  per-user list endpoint (`/me/recipes/<ds>`); operator
   *  `/datastacks/<ds>/tours` always returns 0 because operator YAMLs
   *  are validated at load time. */
  invalid_count?: number;
}

// Plotly's figure JSON. We don't try to type the full Plotly trace shape —
// react-plotly.js consumes it as `data`/`layout` directly. The backend builds
// it server-side via go.Figure.to_json().
export interface PlotResponse {
  figure: { data: unknown[]; layout: Record<string, unknown> };
  meta?: {
    /** Rows after cell-filter mask (or before, if no filter is active). */
    matched_count: number;
    /** Rows before cell-filter mask. Equal to matched_count when no filter. */
    pre_filter_count: number;
    filtered: boolean;
  };
}

/** Catalog entry from `GET /plot_specs`. Drives the SPA's plot picker so
 *  adding a new plot template doesn't require a frontend code change. */
export interface PlotSpecCatalogEntry {
  name: string;
  /** Primary chart kind. Dynamic specs may auto-pick a different kind at
   *  request time based on which axes the SPA binds. */
  kind: "bar" | "histogram" | "scatter" | "stripplot";
  dynamic: boolean;
  description: string;
  /** Source frame the plot reads from. Drives whether the SPA shows a
   *  source-side summary or a unified-frame editor. */
  source: "partners_in" | "partners_out" | "partners_both";
}

export interface PlotSpecCatalogResponse {
  specs: PlotSpecCatalogEntry[];
}

// ---- Feature Explorer ------------------------------------------------------

/** One embedding under a feature table — a 2D scatter view. */
export interface EmbeddingListItem {
  id: string;
  title: string;
  description: string | null;
  axes: [string, string];
  default_color_by: string | null;
  /** Which axis (if any) is depth-shaped; lets the rendering pipeline
   *  flip the axis + overlay layer markers. */
  depth_axis: "x" | "y" | null;
}

/** A manifest-declared category — a named subset of a feature table's
 *  columns used purely for UI organization (channel-picker optgroups,
 *  "+ add plot" menus, mass select/deselect). Columns may appear in
 *  multiple categories; columns not referenced by any category render
 *  under an implicit "Uncategorized" group. */
export interface FeatureCategory {
  id: string;
  title: string;
  description: string | null;
  /** Bare parquet column names (same namespace as `feature_columns`
   *  and `categorical_columns`). The SPA prefixes them with the
   *  feature_table id when matching against the dotted channel
   *  namespace. */
  columns: string[];
}

/** One feature table — the data unit; owns rows, features, and a list
 *  of embeddings (views) declared over those rows. */
export interface FeatureTableListItem {
  id: string;
  title: string;
  description: string | null;
  id_column: string;
  feature_columns: string[] | null;
  categorical_columns: string[];
  depth_columns: string[];
  has_audit: boolean;
  /** Optional manifest-declared categories. Empty array = no
   *  categorization declared; the SPA falls back to grouping by
   *  feature/categorical kind. */
  categories: FeatureCategory[];
  embeddings: EmbeddingListItem[];
}

/** Manifest-level similarity defaults. ``scaling`` selects the
 *  standardization mode (z-score, robust, percentile, raw); ``standardize``
 *  is a legacy boolean kept so older manifests that toggle it off still
 *  translate to ``scaling: raw``; ``clip_percentiles`` is the
 *  outlier-winsorize bounds applied before standardization. The SPA does
 *  not read this block — it's surfaced for inspection only; all
 *  similarity computation happens server-side. */
export interface SimilarityDefaults {
  scaling: "zscore" | "robust" | "percentile" | "raw";
  standardize: boolean;
  clip_percentiles: [number, number] | null;
}

export interface FeatureTableListResponse {
  /** When false, every other field is omitted — the explorer is not
   *  configured for this datastack and the SPA should hide /explore. */
  enabled: boolean;
  cell_id_source_table?: string;
  knn?: SimilarityDefaults;
  feature_tables?: FeatureTableListItem[];
}

/** Tiny histogram summary of one column. ~hundred-bytes wire payload;
 *  L2-cached server-side. Numeric → bin counts + edges. Categorical →
 *  per-value counts. Used as a first-paint accelerant — the full
 *  ``/column`` response is still fetched when the SPA needs per-cell
 *  data for matching.
 *
 *  ``bin_edges`` length is ``bin_counts.length + 1``. The renderer
 *  reads edges directly (not assuming equal-width) so log-binned and
 *  linear histograms share one rendering path. */
export type ColumnHistogramResponse =
  | {
      kind: "numeric";
      bin_min: number;
      bin_max: number;
      bin_edges: number[];
      bin_counts: number[];
      binning: "linear" | "log";
      n_finite: number;
      n_null: number;
      /** True when the request asked for log binning but the column
       *  contained non-positive values, forcing a fallback to linear.
       *  The SPA surfaces this so the toggle reads honestly. */
      log_fallback: boolean;
    }
  | {
      kind: "categorical";
      value_counts: Array<{ value: string; count: number }>;
      n_null: number;
      truncated: boolean;
    };

/** Number of seed cell_ids actually sent to /distance_to_set. Mirrors
 *  ``_MAX_SEED_CELL_IDS`` in cave_data_viewer/api/endpoints/embeddings.py.
 *  When the bag exceeds this, the panel samples down deterministically
 *  to this many ids before computing. */
export const DISTANCE_TO_SET_COMPUTE_SIZE = 20;

/** Soft ceiling on the selection bag for the Grow-Selection panel. The
 *  panel still computes (sampling down to COMPUTE_SIZE), but shows a
 *  warning above this so a runaway lasso doesn't quietly turn into a
 *  20-of-50k compute. */
export const DISTANCE_TO_SET_MAX_SELECTION = 200;

export interface DistanceToSetArgs {
  ds: string;
  featureTableId: string;
  cellIds: string[];
  space: "raw" | "pca" | "mahalanobis" | "embedding";
  /** Required when ``space === "embedding"`` — distance is computed in
   *  this embedding's 2-D axes. Ignored for the other spaces. */
  embeddingId?: string;
  /** PCA only: fraction of total variance the kept components must
   *  explain (0..1). The server resolves the smallest K that hits the
   *  threshold and returns both numbers in the response. Default 0.9
   *  if absent. */
  variance?: number;
  reduction: "centroid" | "nearest" | "mean";
  /** Optional feature-column override; absent = manifest default.
   *  Ignored for ``space === "embedding"`` (pinned to the embedding
   *  axes). */
  featureColumns?: string[];
  /** Top-K truncation. Server returns only the closest ``limit`` cells
   *  (default 2000, max 50000). Even the closest 10% of the universe
   *  is more than the growth workflows need; the truncated payload
   *  keeps the wire transfer + downstream client maps lean. */
  limit?: number;
}

export interface DistanceToSetResponse {
  /** Top-K closest cells, pre-sorted ascending by distance. Length
   *  equals ``n_returned``; full universe size is ``n_universe``. The
   *  truncation cuts the heavy long tail — the SPA's CDF zoom,
   *  union-top-N, and synthetic distance channel all operate within
   *  the returned slice. */
  cell_ids: string[];
  distances: number[];
  space: "raw" | "pca" | "mahalanobis" | "embedding";
  /** Requested variance fraction (echoed); null when ``space !== "pca"``. */
  variance: number | null;
  /** Resolved component count after variance threshold; null when
   *  ``space !== "pca"``. The SPA shows this alongside the variance
   *  slider so the user can see how many components their threshold
   *  actually picked. */
  k_pca: number | null;
  /** Actual fraction of variance the resolved K captures. Usually
   *  slightly above the requested variance (PCA is discrete in
   *  components). Null when ``space !== "pca"``. */
  variance_explained: number | null;
  reduction: "centroid" | "nearest" | "mean";
  /** How many of the requested seeds actually appeared in the feature
   *  matrix. The SPA surfaces "computed from N of M seeds" when
   *  ``n_seed_missing > 0``. */
  n_seed_in_index: number;
  n_seed_missing: number;
  /** Length of the returned arrays (= min(requested limit, n_universe)). */
  n_returned: number;
  /** Full universe size before truncation. Lets the SPA show "K of N"
   *  so the user knows the response is the top slice, not the full
   *  universe. */
  n_universe: number;
  /** Resolved feature columns used for the distance computation. Echoes
   *  the manifest default or the request override; the SPA reflects
   *  this back into the Advanced picker on probe load. */
  feature_columns: string[];
}

export type ResolutionStatus = "ok" | "missing" | "ambiguous";

export interface CellRootResolution {
  cell_id: string;
  root_id: string | null;
  status: ResolutionStatus;
  /** Datastack the cell_id was resolved in. Single-ds path-scoped
   *  /resolve_roots emits a uniform value (the URL's ds); phase-2
   *  body-scoped /resolve_roots will emit per-row source_ds so a
   *  multi-ds batch resolves correctly in one round trip. */
  source_ds?: string;
  /** Only populated when status === "ambiguous". */
  candidates?: string[];
}

export interface ResolveRootsResponse {
  mat_version: string | null;
  resolutions: CellRootResolution[];
}

/** Per-input status from `POST /feature_tables/<ft>/find_cells`:
 *  - `ok`: chunkedgraph aligned + nucleus reverse-resolved cleanly.
 *  - `unaligned`: chunkedgraph couldn't walk the lineage at the
 *    request's mat_version (root unknown to the chunkedgraph or no
 *    usable timestamp).
 *  - `unresolved`: alignment succeeded but the aligned root has no
 *    nucleus mapping in the datastack's lookup view at this
 *    mat_version (cell deleted, or root_id_lookup_main_table is stale).
 */
export type FindCellStatus = "ok" | "unaligned" | "unresolved";

export interface FindCellResult {
  /** Echo of the input root_id (string, since chunkedgraph root_ids
   *  exceed JS Number precision). */
  original_root_id: string;
  /** Aligned root_id at the request's mat_version. `null` when
   *  `status === "unaligned"`. */
  root_id: string | null;
  /** Resolved cell_id on the explorer's universe. `null` when
   *  `status !== "ok"`. */
  cell_id: string | null;
  /** `true` when the chunkedgraph swapped the input for a different
   *  current root (i.e. the input was stale). `false` when the input
   *  was already current at this mat_version. */
  aligned: boolean;
  status: FindCellStatus;
}

export interface FindCellsResponse {
  mat_version: string | null;
  /** One result per input, in input order. */
  results: FindCellResult[];
}

export interface EmbeddingColorBlock {
  column: string;
  kind: "categorical" | "numeric";
  /** Same length as `cell_ids`. Categorical → strings or null;
   *  numeric → numbers or null. */
  values: Array<string | number | null>;
  /** Value → hex map. Present only on categorical channels; lets the
   *  scatter reuse the project's consistent categorical palette so a
   *  predicted_class value lands on the same hex it does in /neuron. */
  color_map?: Record<string, string>;
}

export interface EmbeddingSizeBlock {
  column: string;
  /** Raw numeric values, same length as `cell_ids`. Nullable for
   *  rows where the source column was NaN. The client rank-scales
   *  these to px in UniverseScatter (so the size-range slider is a
   *  free client-side transform with no refetch), and SummaryPanel
   *  bins them for the distribution overlay. */
  values: Array<number | null>;
  raw_range: [number, number];
}

/** Scatter (universe) payload for one embedding view. */
export interface EmbeddingScatterResponse {
  cell_ids: string[];
  /** Per-row datastack tag, dictionary-encoded: `source_ds_values` is
   *  the distinct set and `source_ds_codes[i]` indexes into it for row
   *  `i`. Single-ds manifests therefore ship one string plus a run of
   *  zeros instead of one string per cell; multi-ds manifests (phase 2)
   *  carry several. Read this when routing cross-nav or coloring by
   *  source dataset. */
  source_ds_values?: string[];
  source_ds_codes?: number[];
  /** Per-point x and y values. Nullable because a parquet column
   *  (e.g. a subset-embedding axis) may be null for cells outside the
   *  subset; the scatter drops those points. */
  x: Array<number | null>;
  y: Array<number | null>;
  axes: { x: string; y: string };
  color: EmbeddingColorBlock | null;
  size: EmbeddingSizeBlock | null;
  n_cells: number;
}

/** Universe-aligned values for a single column. Same `cell_ids` order
 *  as `EmbeddingScatterResponse`, so selection masks built against the
 *  scatter index in directly to this response's `values`. Used by the
 *  manual-histogram surface in SummaryPanel and (eventually) by the
 *  differential-features + similarity-expansion features. */
export interface EmbeddingColumnResponse {
  column: string;
  cell_ids: string[];
  /** Parallel per-row datastack tag (same shape as on
   *  `EmbeddingScatterResponse`). Optional for forward compatibility
   *  with older servers. */
  source_ds?: string[];
  n_cells: number;
  kind: "numeric" | "categorical";
  /** Same length + order as `cell_ids`. Numeric → numbers or null;
   *  categorical → strings or null. */
  values: Array<number | null> | Array<string | null>;
  /** Numeric only. [min, max] over the finite values; 0/0 when the
   *  column is entirely null. */
  raw_range?: [number, number];
  /** Categorical only. Value → hex; same palette resolution as the
   *  scatter's `color_map` so a category lands on the same hex
   *  everywhere. */
  color_map?: Record<string, string>;
}

/** Cell-list rows for the explorer's PartnersTable mounting. Shape
 *  mirrors the partners-frame so the same component renders both. */
export interface FeatureTableCellsResponse {
  cell_ids: string[];
  /** Row records keyed by cell_id; parquet columns are prefixed with the
   *  feature_table_id (e.g. `morpho_sample.predicted_class`) so they
   *  share the `<table>.<col>` namespace with decoration columns. */
  rows: PartnerRecord[];
  column_groups: ColumnGroup[];
  matched_count: number;
  total_count: number;
  limit: number;
  limit_hit: boolean;
}
