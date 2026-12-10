import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  type ColumnDef,
  type ColumnFiltersState,
  type RowSelectionState,
  type SortingState,
  flexRender,
  getCoreRowModel,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  useReactTable,
} from "@tanstack/react-table";
import {
  useDatastackInfo,
  useTableRows,
  useTableUniqueValues,
  useTables,
  useTablesUniqueValues,
} from "../api/queries";
import type { DecorationTableStatus, PartnerRecord } from "../api/types";
import type { ApiCallError } from "../api/client";
import { decorationNotAllowedTables } from "../api/decorationTables";
import { migrateStorageKey } from "../hooks/storageMigration";
import { useCrossNavHref } from "../hooks/useCrossNavHref";
import { useNglLink } from "../hooks/useNglLink";
import { parseMatVersion, useSetUrlParams, useUrlParam } from "../hooks/useUrlState";
import {
  CopyableId,
  FilterInput,
  bareColumnName,
  filterValueToParams,
  formatCell,
  inferKind,
  isServerEligibleColumn,
  type ColumnKind,
} from "./tableColumns";
import {
  COLLAPSED_URL_KEY,
  FILTER_PREFIX,
  SORT_URL_KEY,
  completenessFor,
  encodeCollapsed,
  encodeSort,
  filterSignature,
  hasFilterParams,
  hydrateColumnFiltersFromUrl,
  isBaseTableColumn,
  parseCollapsed,
  parseSort,
  readFilterParamsForApi,
} from "./tableRowsUrl";
import { useSessionRecipe } from "../tours/sessionRecipe";
import { TableMetadataBanner } from "./TableMetadata";
import {
  type Bucket,
  DEFAULT_COLLAPSED_BUCKETS,
  buildHeaderGroups,
} from "./columnOrder";
import { CellFilterMenu } from "./CellFilterMenu";
import { DecorationNotAllowedNotice } from "./DecorationNotAllowedNotice";
import { DecorationPicker } from "./explore/DecorationPicker";
import { capForNgl, nglScopeTooltip } from "./nglScope";

const PAGE_SIZE = 50;
// Most CAVE tables (10–100k rows) fit comfortably in 20k; the few that
// exceed it (synapse tables: 300M+ rows) trip the `limit_hit` flag and the
// SPA flips into server-side filter dispatch. Backend caps at 200k, which
// is also the ceiling for the manual "Load all" override (`?limit=200000`).
const ROW_LIMIT = 20_000;
const ROW_LIMIT_MAX = 200_000;
// The server lowers the ceiling when decoration tables are attached
// (`_MAX_ROW_LIMIT_WITH_DEC` in endpoints/table_rows.py): a 200k-row slice
// widened by merged columns is a several-hundred-MB body. Mirrored here so
// the "Load up to N" button offers the number the user will actually get
// rather than one the server will silently clamp.
const ROW_LIMIT_MAX_WITH_DEC = 50_000;

// Legacy persistence key for the collapsed-group set. Collapse state now
// lives in `?coll=` so a shared link and a saved recipe carry it; this key
// is read once, migrated into the URL, and deleted. See `migrateCollapsed`.
const LEGACY_COLLAPSED_STORAGE_KEY = "cdv:v1:tablerows_collapsed_buckets";

// Per-row label cap for the rotated collapsed-group header. Same value the
// PartnersTable uses for visual parity.
const COLLAPSED_LABEL_MAX_CHARS = 5;

function truncateLabel(s: string, max: number): string {
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

/** Extract the position prefix from the first column in the position bucket.
 *  `ctr_pt_position_x` → `ctr_pt`; `pt_position_x` → `pt`; null when the
 *  table has no point column. The caller uses the prefix to pull the row's
 *  `[x, y, z]` triple via `<prefix>_position_<axis>`. */
function firstPositionPrefix(positionColumns: string[]): string | null {
  if (positionColumns.length === 0) return null;
  const m = /^(.+)_position_[xyz]$/.exec(positionColumns[0]);
  return m ? m[1] : null;
}

/** Pull a `[x, y, z]` voxel-coord triple from `row` for the given position
 *  prefix. Returns null when any axis is missing / null / not numeric — a
 *  partial position (e.g. only x set) would be worse than no position
 *  (the viewer would jump to a meaningless place on the other axes). */
function rowPosition(
  row: Row,
  prefix: string,
): [number, number, number] | null {
  const x = row[`${prefix}_position_x`];
  const y = row[`${prefix}_position_y`];
  const z = row[`${prefix}_position_z`];
  if (typeof x !== "number" || typeof y !== "number" || typeof z !== "number") {
    return null;
  }
  return [x, y, z];
}

/** Pick the first row with a usable position; null if none. Used by the
 *  action-bar buttons to choose what point to center the viewer on for a
 *  multi-row scope. */
function firstRowPosition(
  rows: Row[],
  prefix: string | null,
): [number, number, number] | null {
  if (!prefix) return null;
  for (const row of rows) {
    const p = rowPosition(row, prefix);
    if (p) return p;
  }
  return null;
}

/** One-shot read (and clear) of the legacy localStorage collapse set, used
 *  as the default when the URL carries no `?coll=`.
 *
 *  Collapse state used to be a global localStorage preference. It moved to
 *  the URL for the same reason `PartnersTable` moved `hide`/`show`/`coll`
 *  there: a saved recipe and a shared link have to carry it, and adapters
 *  bottom out at URLSearchParams. The trade-off is that it stops being a
 *  cross-table preference — acceptable because `DEFAULT_COLLAPSED_BUCKETS`
 *  still collapses the bookkeeping group everywhere, which was the point
 *  of persisting it.
 *
 *  Returns null when there's nothing to carry over. Always clears the key,
 *  so this runs at most once per browser regardless of outcome. */
function consumeLegacyCollapsed(): string[] | null {
  let parsed: string[] | null = null;
  try {
    // Forward-migrate from the unversioned key first, so a user who never
    // visited after the versioning change isn't skipped.
    migrateStorageKey(
      "cdv:tablerows_collapsed_buckets",
      LEGACY_COLLAPSED_STORAGE_KEY,
      localStorage,
    );
    const raw = localStorage.getItem(LEGACY_COLLAPSED_STORAGE_KEY);
    if (raw) {
      const value = JSON.parse(raw);
      if (Array.isArray(value)) {
        parsed = value.filter((v): v is string => typeof v === "string");
      }
    }
    localStorage.removeItem(LEGACY_COLLAPSED_STORAGE_KEY);
  } catch {
    /* localStorage unavailable in some embeds; nothing to migrate */
  }
  return parsed;
}

/** Human-readable merge outcome for one attached table.
 *
 *  The match counts are the join-coverage disclosure: a blank merged cell
 *  is otherwise ambiguous between "this root has no record in that table"
 *  and "this root isn't in this materialization." */
function describeAttached(info: DecorationTableStatus): string {
  if (info.status === "unavailable") {
    return "failed to load — its columns are omitted, not empty";
  }
  const parts: string[] = [];
  const matched = info.rows_matched;
  const unmatched = info.rows_unmatched;
  if (matched !== undefined && unmatched !== undefined) {
    const total = matched + unmatched;
    parts.push(
      `${matched.toLocaleString()} of ${total.toLocaleString()} rows matched`,
    );
  }
  if (info.status === "stale") parts.push("values may be stale");
  // The m:1 disclosure. A decoration is only interpretable when it carries
  // at most one row per cell; where it doesn't, those cells merge to blank
  // and would otherwise be indistinguishable from cells that genuinely have
  // no annotation.
  const ambiguous = info.rows_ambiguous ?? 0;
  if (ambiguous > 0) {
    const eg = (info.ambiguous_sample ?? []).slice(0, 2).join(", ");
    parts.push(
      `${ambiguous.toLocaleString()} shown row${ambiguous === 1 ? "" : "s"} ` +
        `have conflicting entries in this table and are blank` +
        (eg ? ` (e.g. ${eg})` : ""),
    );
  }
  return parts.length > 0 ? parts.join(" · ") : info.status;
}

type Row = Record<string, unknown>;

export function TableRowsView() {
  const { name } = useParams<{ name: string }>();
  const [ds] = useUrlParam("ds");
  const [mv] = useUrlParam("mv");
  const matVersion = parseMatVersion(mv);
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  // Server-side filter params live on the URL with an `f_` prefix; pluck
  // them straight off the URL for the rows query so the request signature
  // tracks the URL state without needing a separate client-side cache.
  const filtersForApi = useMemo(
    () => readFilterParamsForApi(searchParams),
    [searchParams],
  );

  // Honor a `?limit=` URL param up to the backend ceiling so a user who has
  // hit the cap can opt into the heavier 200k pull. Out-of-range / malformed
  // values fall back to the default — refusing to render would be worse UX
  // than silently clamping. The applied value flows into the query key, so
  // the bigger fetch is a fresh request rather than a cache hit on the
  // 20k slice.
  const rowLimit = useMemo(() => {
    const raw = searchParams.get("limit");
    if (!raw) return ROW_LIMIT;
    const n = Number(raw);
    if (!Number.isFinite(n)) return ROW_LIMIT;
    return Math.max(ROW_LIMIT, Math.min(ROW_LIMIT_MAX, Math.floor(n)));
  }, [searchParams]);

  // Attached decoration tables (`?dec=`) and the join column (`?on=`).
  // `dec` is the same key, same comma-separated encoding, every other
  // surface uses — which also means `useCrossNavHref` carries an
  // attachment set through to /neuron for free.
  const attachedTables = useMemo(() => {
    const raw = searchParams.get("dec");
    return raw ? raw.split(",").filter(Boolean) : [];
  }, [searchParams]);
  // Merged-column predicates. Owned by `CellFilterMenu` (the same builder
  // /explore and /neuron use for `?cells=`), passed straight through — the
  // backend parses the clause grammar.
  const decFilter = searchParams.get("dec_filter");

  const data = useTableRows(
    ds && name
      ? {
          ds, table: name, matVersion, limit: rowLimit,
          filters: filtersForApi,
          attachTables: attachedTables,
          decFilter,
        }
      : null,
  );
  // The list query is cached by TanStack Query (1h staleTime), so navigating
  // here from the table browser is an instant hit. Direct-URL navigation
  // triggers a parallel list fetch — the banner fills in when the list
  // resolves; the rows query usually settles later anyway, so the metadata
  // is in place before the user sees data.
  const tableList = useTables(ds, matVersion);
  const metadataItem = useMemo(() => {
    if (!tableList.data || !name) return null;
    return tableList.data.tables.find((t) => t.name === name) ?? null;
  }, [tableList.data, name]);

  const setUrlParams = useSetUrlParams();

  // Per-tab session recipe, so switching datastacks restores this table's
  // overlay (attachments / filters / sort) rather than dropping it. The
  // table name rides in via extras because it's a path segment, not a
  // query param.
  useSessionRecipe("tables", name ? { table: name } : undefined);

  // Sorting is view state, not chrome: "sharing a link reproduces the view
  // exactly" (CLAUDE.md URL-first). Derived from `?sort=`, written back
  // through the batch helper. Note sorting is still applied *client-side*
  // over the loaded slice — `TableQuery` has no ORDER BY and CAVE ordering
  // isn't dependable — so a partial slice sorts only what it loaded, which
  // is what the completeness pill already discloses.
  // Deliberately not validated against the column list: doing so would
  // drop a shared link's sort before the first response lands, and an
  // unknown id is harmless to TanStack.
  const sorting = useMemo<SortingState>(
    () => parseSort(searchParams.get(SORT_URL_KEY)),
    [searchParams],
  );
  const setSorting = useCallback(
    (updater: SortingState | ((prev: SortingState) => SortingState)) => {
      const next = typeof updater === "function" ? updater(sorting) : updater;
      setUrlParams({ [SORT_URL_KEY]: encodeSort(next) });
    },
    [sorting, setUrlParams],
  );
  // Two filter states:
  //   - `columnFilters` is the *applied* set: drives TanStack's filter
  //     model and mirrors the URL (the API request signature).
  //   - `filterDraft` is the *draft* set: what the user is currently
  //     editing in the per-column filter row.
  // In client mode the two move together (the same setter writes both),
  // so the existing instant-filter behavior is unchanged. In server mode
  // they diverge: typing updates the draft only; clicking "Run query" or
  // pressing Enter commits draft → applied → URL → refetch.
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>([]);
  const [filterDraft, setFilterDraft] = useState<ColumnFiltersState>([]);
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({});
  // Collapse state lives in `?coll=` (absent = defaults, `-` = nothing
  // collapsed). Keyed by group *name* as a plain string rather than the
  // closed `Bucket` union, so attached decoration-table groups can share
  // the mechanism in the next step.
  const collapsed = useMemo(
    () => parseCollapsed(searchParams.get(COLLAPSED_URL_KEY), DEFAULT_COLLAPSED_BUCKETS),
    [searchParams],
  );

  // Server-mode flag: starts off, flips on permanently the first time a
  // response comes back capped (`limit_hit: true`) OR the URL arrives with
  // filter params (a shared / refreshed link from a previous server-mode
  // session). Once on, stays on for the lifetime of this view — we don't
  // bounce between modes per keystroke.
  const [serverModeEngaged, setServerModeEngaged] = useState(() =>
    hasFilterParams(searchParams),
  );

  // One-shot migration of the legacy localStorage collapse preference into
  // `?coll=`. Same shape as PartnersTable's hide/show/coll migration: only
  // when the URL has no opinion yet, `replace: true` so it adds no history
  // entry, and the ref blocks a re-run even if a later recipe apply clears
  // the param.
  const collapseMigratedRef = useRef(false);
  useEffect(() => {
    if (collapseMigratedRef.current) return;
    collapseMigratedRef.current = true;
    if (searchParams.get(COLLAPSED_URL_KEY) !== null) return;
    const legacy = consumeLegacyCollapsed();
    if (legacy && legacy.length > 0) {
      setUrlParams(
        { [COLLAPSED_URL_KEY]: encodeCollapsed(new Set(legacy)) },
        { replace: true },
      );
    }
  }, [searchParams, setUrlParams]);


  // Toggling writes the *complete effective set* rather than a delta, so
  // the URL is self-describing: a link with `?coll=` doesn't depend on the
  // reader's defaults matching the writer's.
  const toggleGroupCollapsed = useCallback(
    (key: string) => {
      const next = new Set(collapsed);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      setUrlParams({ [COLLAPSED_URL_KEY]: encodeCollapsed(next) });
    },
    [collapsed, setUrlParams],
  );

  const rows = data.data?.rows ?? [];
  const columnGroups = useMemo(
    () => buildHeaderGroups(
      data.data?.columns ?? [], rows, data.data?.column_groups ?? [],
    ),
    [data.data?.columns, rows],
  );
  const columnNames = useMemo(
    () => columnGroups.flatMap((g) => g.columns),
    [columnGroups],
  );

  // Names of every root_id column the table exposes. Drives both the inline
  // per-cell action buttons and the "open all in NGL" union.
  // Base-table root_id columns only. A merged root-shaped column would
  // otherwise inject foreign segments into the Neuroglancer "all N" scope.
  // (`_decoration_df_to_lookup` strips `*_root_id` from snapshots upstream,
  // so this is belt-and-braces — but the scope is a scientific claim, so
  // the client guards it too.)
  const rootIdColumns = useMemo(
    () => columnGroups.find(
      (g) => g.kind === "bucket" && g.bucket === "root_id",
    )?.columns ?? [],
    [columnGroups],
  );

  // First *_pt_position prefix in the table's position bucket, e.g. `ctr_pt`
  // (synapse tables) or `pt` (single-point tables). Used to center the
  // Neuroglancer viewer on the first row in scope when generating a link.
  const positionPrefix = useMemo(() => {
    const positionCols = columnGroups.find(
      (g) => g.kind === "bucket" && g.bucket === "position",
    )?.columns ?? [];
    return firstPositionPrefix(positionCols);
  }, [columnGroups]);

  // Voxel resolution for the NGL data-dimension. The rows endpoint queries
  // CAVE with `desired_resolution=client.info.viewer_resolution()`, so the
  // position columns come back rescaled to the datastack's *viewer*
  // resolution — NOT the table's stored `voxel_resolution`. Use the
  // datastack info's voxel_resolution field (which is set from
  // viewer_resolution_x/y/z) to match. Without this, opening NGL on a
  // table whose stored resolution differs from the viewer's would center
  // the viewer in the wrong place.
  const datastackInfo = useDatastackInfo(ds);
  const voxelResolution = useMemo<[number, number, number] | undefined>(() => {
    const v = datastackInfo.data?.voxel_resolution;
    if (!v || v.length !== 3) return undefined;
    return [v[0], v[1], v[2]];
  }, [datastackInfo.data]);

  // Distinct-value universe across the attached tables, merged and keyed
  // `${table}.${col}` — which is the shape CellFilterPanel's categorical
  // dropdowns want. Shares cache entries with the base table's /values.
  const attachedValues = useTablesUniqueValues(ds, attachedTables, matVersion);

  const decorationByTable = useMemo(() => {
    const out: Record<string, DecorationTableStatus> = {};
    for (const t of data.data?.decorations?.tables ?? []) out[t.name] = t;
    return out;
  }, [data.data?.decorations]);

  // A request that 422s with `ambiguous_join_column` returns no columns, so
  // `rootIdColumns` is empty and the picker below would never render — the
  // user could not choose the column the error is asking them to choose.
  // The 422 body carries the candidates precisely so the view can recover
  // in place; fall back to them.
  const joinAmbiguity = useMemo(() => {
    const err = data.error as ApiCallError | undefined;
    if (!err || err.body?.code !== "ambiguous_join_column") return null;
    const raw = err.body?.details?.candidates;
    return Array.isArray(raw)
      ? raw.filter((c): c is string => typeof c === "string")
      : [];
  }, [data.error]);

  // Root-id columns of the BASE table (a merged root-shaped column is
  // never one of these — they come from the base bucket).
  const joinCandidates = rootIdColumns.length > 0 ? rootIdColumns : joinAmbiguity ?? [];

  // Whether this table's rows are *about one cell*.
  //
  // Decorations are cell annotations. A table with two segment columns — a
  // synapse table, with `pre_` and `post_` — has rows about *edges*, and
  // attaching cell annotations to an edge is a connectivity question that
  // `/neuron` answers properly, against the full edge set rather than a
  // capped 20k slice. "Which column do I join on?" is that mismatch
  // surfacing, not a preference worth a dropdown: `pre_` and `post_` are
  // two different questions.
  //
  // So attach isn't offered here at all, which is also why there is no
  // join-column picker: with one candidate there is nothing to pick, and
  // with several the answer is "use the other tool".
  const isCellShaped = joinCandidates.length === 1;
  const effectiveJoinColumn =
    data.data?.decorations?.join_column ?? joinCandidates[0] ?? null;

  // Attaching / detaching. Both write `?dec=` plus any cleanup in ONE
  // batched call — two writes would race, and a detach that left state
  // behind pointing at a table that's no longer attached would 422 on the
  // next request.
  const onAttachedChange = useCallback(
    (next: string[]) => {
      const removed = attachedTables.filter((t) => !next.includes(t));
      const updates: Record<string, string | null> = {
        dec: next.length > 0 ? next.join(",") : null,
      };
      // A sort on a detached table's column would dangle.
      if (removed.length > 0 && sorting.length > 0) {
        const kept = sorting.filter(
          (entry) => !removed.some((t) => entry.id.startsWith(`${t}.`)),
        );
        if (kept.length !== sorting.length) {
          updates[SORT_URL_KEY] = encodeSort(kept);
        }
      }
      setUrlParams(updates);
    },
    [attachedTables, sorting, setUrlParams],
  );

  const columnKinds = useMemo(() => {
    const kinds: Record<string, ColumnKind> = {};
    for (const c of columnNames) kinds[c] = inferKind(c, rows);
    return kinds;
  }, [columnNames, rows]);

  // Engage server mode the first time a response comes back capped, OR the
  // first time the URL carries filter params.
  //
  // The URL half has to be an effect, not a mount-time initializer: the URL
  // can now change from outside this component (applying a table recipe
  // navigates in place), and a mount-only check would leave the view in
  // client mode while server filters sat in the URL — the filter row would
  // show values that TanStack was also trying to apply locally. Still
  // latching: once on, it stays on for the life of the view.
  useEffect(() => {
    if (serverModeEngaged) return;
    if (data.data?.limit_hit || hasFilterParams(searchParams)) {
      setServerModeEngaged(true);
    }
  }, [data.data?.limit_hit, serverModeEngaged, searchParams]);

  // Hydrate filter state from `f_*` URL params once the first response's
  // column list lands. Both `columnFilters` (TanStack/applied) and
  // `filterDraft` (the editable working set) seed from the URL — they're
  // in sync at this point and only diverge when the user starts typing.
  //
  // Keyed on the *filter signature* rather than once-per-mount. A
  // once-per-mount guard was fine while nothing but `runQuery` wrote these
  // params, but an in-place recipe apply rewrites them under a mounted
  // view and would have been ignored. Comparing signatures gives both
  // behaviors from one rule: a self-initiated `runQuery` writes the same
  // signature it just derived from the draft, so this no-ops; an external
  // rewrite produces a different one and re-hydrates.
  const hydratedSignatureRef = useRef<string | null>(null);
  const urlFilterSignature = useMemo(() => filterSignature(searchParams), [searchParams]);
  useEffect(() => {
    if (!serverModeEngaged) return;
    if (columnNames.length === 0) return;
    if (hydratedSignatureRef.current === urlFilterSignature) return;
    hydratedSignatureRef.current = urlFilterSignature;
    const next = hydrateColumnFiltersFromUrl(searchParams, columnNames, columnKinds);
    setColumnFilters(next);
    setFilterDraft(next);
  }, [serverModeEngaged, columnNames, columnKinds, searchParams, urlFilterSignature]);

  // Filter-input plumbing for the per-column filter row. The two modes
  // diverge here:
  //   - Client mode: read/write straight to TanStack via the column header
  //     so filter changes apply instantly to the loaded slice.
  //   - Server mode: read/write the draft state. The draft doesn't filter
  //     the table until `runQuery` commits it.
  // Splitting this here (rather than inside FilterInput) keeps FilterInput
  // unchanged and lets the table render code stay declarative.
  const getFilterValue = useCallback(
    (col: string): unknown => {
      if (serverModeEngaged) {
        return filterDraft.find((f) => f.id === col)?.value;
      }
      return columnFilters.find((f) => f.id === col)?.value;
    },
    [columnFilters, filterDraft, serverModeEngaged],
  );

  const setFilterValue = useCallback(
    (col: string, value: unknown) => {
      const upsert = (prev: ColumnFiltersState): ColumnFiltersState => {
        const next = prev.filter((f) => f.id !== col);
        const empty = value === undefined || value === null || value === "";
        if (!empty) next.push({ id: col, value });
        return next;
      };
      setFilterDraft(upsert);
      if (!serverModeEngaged) setColumnFilters(upsert);
    },
    [serverModeEngaged],
  );

  // Apply the current draft as a server-side query. Writes the URL
  // (which `useTableRows` keys off) and updates `columnFilters` so
  // TanStack's local filtering matches the server's response shape
  // for any further client-only refinement (e.g. substring narrowing
  // within the new server-filtered result set).
  const runQuery = useCallback(() => {
    if (!serverModeEngaged) return;
    setColumnFilters(filterDraft);
    // Drop the whole stale `f_*` family and set the new one atomically —
    // two `setSearchParams` calls would hit the read-at-call-time race
    // `useSetUrlParams` exists to avoid.
    const updates: Record<string, string | null> = {};
    for (const f of filterDraft) {
      const kind = columnKinds[f.id];
      // A merged `<table>.<col>` filter is NOT a base-table filter: the
      // backend would reject the dotted name (422 `invalid_filter`). Those
      // predicates ride in `?dec_filter=` instead; until that is wired,
      // they stay client-only over the loaded slice.
      if (!kind || !isBaseTableColumn(f.id) || !isServerEligibleColumn(f.id, kind)) continue;
      const params = filterValueToParams(f.id, kind, f.value);
      for (const [k, v] of Object.entries(params)) {
        updates[`${FILTER_PREFIX}${k}`] = v;
      }
    }
    setUrlParams(updates, { deletePrefixes: [FILTER_PREFIX] });
  }, [serverModeEngaged, filterDraft, columnKinds, setUrlParams]);

  // Pending-change detection: in server mode, draft and applied diverge
  // until Run is clicked (or Enter is pressed). The action-bar Run button
  // enables on this signal.
  const hasPendingFilterChanges = useMemo(() => {
    if (!serverModeEngaged) return false;
    if (filterDraft.length !== columnFilters.length) return true;
    const applied = new Map(columnFilters.map((f) => [f.id, f.value]));
    for (const f of filterDraft) {
      if (!applied.has(f.id)) return true;
      // JSON.stringify is overkill for primitives but handles the range
      // dict case (`{min, max}`) without bespoke equality.
      if (JSON.stringify(applied.get(f.id)) !== JSON.stringify(f.value)) return true;
    }
    return false;
  }, [serverModeEngaged, filterDraft, columnFilters]);

  // Full distinct-value universe for the table's string columns. The
  // dedicated /values endpoint surfaces every selectable value across the
  // entire table — without it, capped tables would offer dropdowns with
  // only the categories that happened to land in the loaded slice. Skipped
  // for views (CAVE doesn't expose get_unique_string_values for them).
  const isViewTarget = data.data?.is_view === true;
  const uniqueValues = useTableUniqueValues(
    ds, name ?? null, matVersion, !isViewTarget,
  );

  const categoryOptions = useMemo(() => {
    const options: Record<string, string[]> = {};
    const upstreamValues = uniqueValues.data?.values ?? {};
    for (const c of columnNames) {
      if (columnKinds[c] !== "category") continue;
      const values = new Set<string>();
      // Upstream universe is the authoritative source — covers categories
      // that exist beyond the loaded cap.
      for (const v of upstreamValues[c] ?? []) values.add(v);
      // Augment with what's actually visible in the loaded slice. Picks up
      // the synthetic `(none)` label for null cells (CAVE doesn't return
      // that) and absorbs any values that drifted between the materialization
      // we queried for unique values and the rows we actually rendered.
      for (const r of rows) {
        const v = r[c];
        if (v === null || v === undefined) values.add("(none)");
        else values.add(String(v));
      }
      options[c] = [...values].sort();
    }
    return options;
  }, [columnNames, columnKinds, rows, uniqueValues.data]);

  // Cross-nav builder for the row-action "→" button. Inter-view (table
  // → neuron) so URL state doesn't carry across — the user's table
  // filters / pagination / column visibility don't belong on the
  // destination neuron page.
  const buildNeuronHref = useCrossNavHref({
    ds: ds ?? "",
    matVersion,
    from: `table:${name ?? ""}`,
    // Carry the attached tables across. `dec` is the same key with the same
    // encoding on /neuron, so a user who attached proofreading status here
    // keeps it on the cell they clicked through to — which is the whole
    // point of the two halves sharing one decoration vocabulary.
    decorationTables: attachedTables,
    // Everything else is table-specific (base filters name this table's
    // columns, sort names its columns) and must not follow.
    inheritParams: false,
  });
  const goToNeuron = useCallback(
    (rid: string) => {
      if (!ds || !name) return;
      navigate(buildNeuronHref(rid));
    },
    [ds, name, navigate, buildNeuronHref],
  );

  const ngl = useNglLink();
  const openSegmentsInNGL = useCallback(
    (rootIds: string[], position?: [number, number, number]) => {
      if (!ds || rootIds.length === 0) return Promise.resolve(false);
      // Two-stage cap, shared byte-for-byte with the Feature Explorer (see
      // `components/nglScope.ts`). A filtered cell-type set is routinely
      // thousands of segments and the backend refuses more than 10k, so
      // without this a wide scope either 422s or gets truncated with no
      // disclosure. Everything loads; only the render set is capped.
      const scope = capForNgl(rootIds);
      return ngl.open({
        kind: "segments",
        ds,
        matVersion,
        rootIds: scope.loaded,
        visibleRootIds: scope.visible,
        position,
        voxelResolution: position ? voxelResolution : undefined,
      });
    },
    [ds, matVersion, ngl, voxelResolution],
  );

  // Build the leaf column defs once per bucketing — sort/filter behavior
  // doesn't depend on collapse state, so the inner factory stays stable
  // across collapse toggles.
  const leafColumnDefs = useMemo(() => {
    const map: Record<string, ColumnDef<Row>> = {};
    const rootIdSet = new Set(rootIdColumns);
    for (const c of columnNames) {
      const kind = columnKinds[c];
      const isRootIdCol = rootIdSet.has(c);
      const def: ColumnDef<Row> = {
        id: c,
        accessorFn: (row) => row[c],
        // Merged columns arrive as `<table>.<col>`; the group header above
        // already names the table, so show only the bare column here.
        // Repeating the table name in every leaf makes the columns
        // enormously wide for no information.
        header: bareColumnName(c),
        // root_id cells get inline action buttons (→ neuron view, ↗ NGL)
        // alongside the click-to-copy id widget. The cell renderer pulls
        // the row's own pt_position so a single-row NGL link opens centered
        // on that synapse / soma / point.
        cell: isRootIdCol
          ? (ctx) => {
              const pos = positionPrefix
                ? rowPosition(ctx.row.original, positionPrefix) ?? undefined
                : undefined;
              return (
                <RootIdCell
                  value={ctx.getValue()}
                  onView={goToNeuron}
                  onOpenNGL={(rid) => openSegmentsInNGL([rid], pos)}
                />
              );
            }
          : c === "id" || c === "cell_id" || /_id$/.test(c)
            ? (ctx) => <CopyableId value={ctx.getValue()} />
            : (ctx) => formatCell(ctx.getValue()),
        sortingFn: kind === "number" ? "basic" : "alphanumeric",
        filterFn: filterFnFor(kind, c),
      };
      map[c] = def;
    }
    return map;
  }, [columnNames, columnKinds, rootIdColumns, positionPrefix, goToNeuron, openSegmentsInNGL]);

  // Build TanStack column groups. Collapsed buckets render a single
  // placeholder leaf so the rotated header still draws — matches the
  // PartnersTable visual contract.
  const columns = useMemo<ColumnDef<Row>[]>(() => {
    return columnGroups.map((g) => {
      const isCollapsed = collapsed.has(g.key);
      const leafs: ColumnDef<Row>[] = isCollapsed
        ? [{
            id: `__collapsed__:${g.key}`,
            header: "",
            cell: () => null,
            accessorFn: () => null,
            enableSorting: false,
            enableColumnFilter: false,
            meta: { collapsedPlaceholder: true },
          }]
        : g.columns
            .map((c) => leafColumnDefs[c])
            .filter((d): d is ColumnDef<Row> => Boolean(d));
      const collapsedLabel = isCollapsed
        ? truncateLabel(g.label, COLLAPSED_LABEL_MAX_CHARS)
        : null;
      const headerRender = isCollapsed
        ? collapsedLabel ?? ""
        : () => <span className="group-label">{g.label}</span>;
      return {
        id: `group:${g.key}`,
        header: headerRender,
        meta: {
          groupKey: g.key, bucket: g.bucket, label: g.label,
          collapsed: isCollapsed, kind: g.kind,
        },
        columns: leafs,
      };
    });
  }, [columnGroups, leafColumnDefs, collapsed]);

  // Leaf column ids actually mounted right now. A collapsed group swaps its
  // leaves for a single placeholder, so its columns are absent from the
  // table even though a filter or sort may still name one.
  const mountedLeafIds = useMemo(() => {
    const ids = new Set<string>();
    for (const group of columns) {
      for (const leaf of (group as { columns?: ColumnDef<Row>[] }).columns ?? []) {
        if (leaf.id) ids.add(leaf.id);
      }
    }
    return ids;
  }, [columns]);

  // Narrow the state handed to TanStack to columns it can actually resolve.
  // Collapsing a group whose column carries a filter or sort otherwise logs
  // `[Table] Column with id '<col>' does not exist.` on every render, and
  // that noise buries real errors.
  //
  // Only the *view model* is narrowed — `columnFilters` and `?sort=` keep the
  // full set, so the filter still rides along on the server request and both
  // reappear intact when the group is expanded.
  const tableColumnFilters = useMemo(
    () => columnFilters.filter((f) => mountedLeafIds.has(f.id)),
    [columnFilters, mountedLeafIds],
  );
  const tableSorting = useMemo(
    () => sorting.filter((sortEntry) => mountedLeafIds.has(sortEntry.id)),
    [sorting, mountedLeafIds],
  );

  const table = useReactTable<Row>({
    data: rows,
    columns,
    state: { sorting: tableSorting, columnFilters: tableColumnFilters, rowSelection },
    onSortingChange: setSorting,
    onColumnFiltersChange: setColumnFilters,
    onRowSelectionChange: setRowSelection,
    // Many tables have a unique `id` column (the schema primary key).
    // When missing (some views), fall back to row index so selection
    // still works — the trade-off is that re-sorting changes the index
    // and clears selection, but views that lack `id` are rare enough
    // that's acceptable.
    getRowId: (row, index) => {
      const id = row["id"];
      return id !== null && id !== undefined ? String(id) : `__idx_${index}`;
    },
    enableRowSelection: true,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    initialState: { pagination: { pageSize: PAGE_SIZE } },
  });

  const filteredRows = table.getFilteredRowModel().rows;
  const filteredCount = filteredRows.length;
  // Any filter at all, from either engine. Server-applied merged predicates
  // never appear in `columnFilters` and don't change `filteredCount`, so the
  // old `columnFilters.length > 0 && filteredCount !== rows.length` test
  // would hide the "filtered" NGL button exactly when a merged filter was
  // the only thing narrowing the set.
  const anyFilterActive =
    columnFilters.length > 0
    || Object.keys(filtersForApi).length > 0
    || !!data.data?.post_merge_filtered;
  const selectedRowIds = Object.keys(rowSelection);

  // Completeness pill state — the load-bearing scientific disclosure.
  // Derived by `completenessFor` in `tableRowsUrl.ts` so the wording of
  // each branch is unit-tested; see that function for what each state
  // does and doesn't claim.
  const limitHit = !!data.data?.limit_hit;
  const hasServerFilter = Object.keys(filtersForApi).length > 0;
  // The cap the SERVER applied. `rowLimit` is only what we asked for, and
  // the two diverge whenever tables are attached — quoting the request in
  // the completeness disclosure would state a cap that never existed.
  const appliedLimit = data.data?.limit ?? rowLimit;
  const effectiveMaxLimit =
    attachedTables.length > 0 ? ROW_LIMIT_MAX_WITH_DEC : ROW_LIMIT_MAX;
  const completeness = useMemo(
    () =>
      completenessFor({
        limitHit,
        hasBaseFilter: hasServerFilter,
        postMergeFiltered: !!data.data?.post_merge_filtered,
        // Count what is actually on screen. A client-only filter narrows
        // the display without touching the server result, so reporting the
        // full loaded count here would contradict the row counter beside
        // the pill.
        rowCount: filteredCount,
        clientFiltered: filteredCount !== rows.length,
        scannedCount: data.data?.scanned_count,
        limit: appliedLimit,
        requestedLimit: rowLimit,
        hasAttachments: attachedTables.length > 0,
        decorationStatus: data.data?.decorations?.status,
      }),
    [
      limitHit, hasServerFilter, filteredCount, rows.length, appliedLimit,
      rowLimit, attachedTables.length,
      data.data?.post_merge_filtered, data.data?.scanned_count,
      data.data?.decorations?.status,
    ],
  );

  // Collect *_root_id values across a row scope. Drives the action-bar
  // "Open N in NGL" buttons. Returns sorted-deduplicated strings — the
  // backend dedupes too, but client-side dedup gives the user an honest
  // count *before* clicking.
  const collectRootIds = useCallback(
    (scopeRows: Row[]): string[] => {
      const out = new Set<string>();
      for (const row of scopeRows) {
        for (const col of rootIdColumns) {
          const v = row[col];
          if (v === null || v === undefined) continue;
          const s = typeof v === "number" ? String(v) : String(v);
          if (s === "0" || s === "") continue;
          out.add(s);
        }
      }
      return [...out];
    },
    [rootIdColumns],
  );

  const allRootIds = useMemo(() => collectRootIds(rows), [collectRootIds, rows]);
  const filteredRootIds = useMemo(
    () => collectRootIds(filteredRows.map((r) => r.original)),
    [collectRootIds, filteredRows],
  );
  const selectedScopeRows = useMemo(
    () => filteredRows.filter((r) => selectedRowIds.includes(r.id)).map((r) => r.original),
    [filteredRows, selectedRowIds],
  );
  const selectedRootIds = useMemo(
    () => collectRootIds(selectedScopeRows),
    [collectRootIds, selectedScopeRows],
  );

  if (!ds || !name) return <p>Pick a datastack and a table.</p>;

  const backCarry = new URLSearchParams();
  if (ds) backCarry.set("ds", ds);
  if (mv) backCarry.set("mv", mv);

  const hasRootIds = rootIdColumns.length > 0 && allRootIds.length > 0;

  return (
    <div className="table-rows-view">
      <div className="table-rows-breadcrumb">
        <Link to={`/tables?${backCarry}`}>← tables</Link>
      </div>
      <TableMetadataBanner item={metadataItem} fallbackName={name} />

      {/* Attach other annotation tables' columns onto these rows.
          Immediate-apply, unlike the per-column filter row's draft/commit
          model: attaching is one deliberate click, the same cost profile
          as "Load up to 200,000" (also immediate). Gating the most
          discoverable new affordance behind "Run query" would read as
          broken. */}
      <div className="table-attach-row">
        {matVersion === "live" ? (
          <span className="hint">
            Pick a materialized version to attach annotation tables
            (views have no live query).
          </span>
        ) : !isCellShaped && joinCandidates.length > 1 ? (
          // Rows about edges, not cells — see `isCellShaped`. Attaching is
          // not offered rather than offered-and-then-refused.
          <span className="hint">
            {name} has two segment columns ({joinCandidates.join(", ")}), so its
            rows describe connections rather than single cells. Annotating
            those is a connectivity question —{" "}
            <Link to={`/neuron?${backCarry}`}>open a cell in Neuron View</Link>{" "}
            to see its partners with annotations attached.
          </span>
        ) : !isCellShaped ? (
          <span className="hint">
            {name} has no segment column, so there is nothing for cell
            annotations to attach to.
          </span>
        ) : (
          <>
            <DecorationPicker
              ds={ds}
              matVersion={matVersion}
              attached={attachedTables}
              onChange={onAttachedChange}
            />
            {attachedTables.length > 0 && effectiveJoinColumn && (
              <span className="hint">joined on {effectiveJoinColumn}</span>
            )}
            {attachedTables.length > 0 && (data.data?.column_groups?.length ?? 0) > 0 && (
              <CellFilterMenu
                label="Merged filter"
                urlKey="dec_filter"
                placement="down"
                columnGroups={data.data?.column_groups ?? []}
                sampleRows={rows as PartnerRecord[]}
                availableValues={attachedValues.values}
                onClearScope={() => setUrlParams({ dec_filter: null })}
              />
            )}
            {data.isFetching && attachedTables.length > 0 && (
              <span className="hint" title={
                "Loading the attached tables. The first attach of a table "
                + "pulls its whole snapshot from CAVE; later ones are served "
                + "from cache."
              }>
                attaching…
              </span>
            )}
            {data.data?.decoration_status === "stale" && (
              <span className="hint" title={
                "The attached tables' values were served from a stale cache "
                + "and could not be refreshed in place. They are valid but "
                + "of unknown age; reload to re-query."
              }>
                decorations may be stale
              </span>
            )}
            {(data.data?.decorations?.tables ?? []).some(
              (t) => (t.rows_ambiguous ?? 0) > 0,
            ) && (
              <span
                className="filter-local-warning"
                title={(data.data?.decorations?.tables ?? [])
                  .filter((t) => (t.rows_ambiguous ?? 0) > 0)
                  .map(
                    (t) =>
                      `${t.name}: ${t.rows_ambiguous!.toLocaleString()} of the rows ` +
                      "shown have more than one entry in that table, so no single " +
                      "value can be displayed for them. They are blank for that " +
                      "reason, not because the cell is unannotated.",
                  )
                  .join("\n")}
              >
                ⚠ {(data.data?.decorations?.tables ?? [])
                  .reduce((n, t) => n + (t.rows_ambiguous ?? 0), 0)
                  .toLocaleString()}{" "}
                rows blank from conflicting annotations
              </span>
            )}
            {data.data?.decorations?.status === "degraded" && (
              <span className="filter-local-warning" title={
                "At least one attached table failed to load. Its columns are "
                + "omitted rather than shown blank, so you can tell the "
                + "difference from real absent data."
              }>
                ⚠ some attachments unavailable
              </span>
            )}
          </>
        )}
      </div>
      {data.isFetching && !data.data && <p>Loading…</p>}
      {data.error && joinAmbiguity !== null ? (
        // Recoverable, not a failure: the user attached a table to a table
        // with two root_id columns (a synapse table has `pre_` and
        // `post_`). Guessing would label every merged value as belonging to
        // the wrong side of the synapse, so we ask — in UI terms, with the
        // picker right above, rather than naming an API parameter.
        <p className="notice">
          {name} has more than one segment column, so it isn’t obvious which
          one the attached tables should describe. Pick one under
          “join on” above
          {joinAmbiguity.length > 0 ? ` (${joinAmbiguity.join(" or ")})` : ""}.
        </p>
      ) : data.error && decorationNotAllowedTables(data.error) !== null ? (
        // A stale URL / recipe attached a table the datastack disallows;
        // the picker above no longer offers it.
        <DecorationNotAllowedNotice
          tables={decorationNotAllowedTables(data.error) ?? []}
          ds={ds}
          mv={mv}
        />
      ) : data.error ? (
        <p className="error">{(data.error as Error).message}</p>
      ) : null}
      {data.data && (
        <div className="partners">
          <div className="actions">
            {/* Completeness pill — always rendered; the load-bearing
                disclosure that this view is honest about partial results. */}
            <span
              className={
                `completeness-pill completeness-${completeness.state}`
                + (completeness.degraded ? " is-degraded" : "")
              }
              title={completeness.tooltip}
            >
              {completeness.label}
            </span>
            {/* Manual cap-override. Only surfaces when the response was
                truncated AND we're still on the default 20k slice — once the
                user has bumped to 200k the button has nothing more to offer
                and we hide it rather than render a permanent "you're at the
                ceiling" disabled chip. The bigger pull can take several
                seconds and may slow per-keystroke filter / sort, so the
                tooltip is the manual-override caveat. */}
            {limitHit && appliedLimit < effectiveMaxLimit && (
              <button
                className="load-more"
                onClick={() => setUrlParams({ limit: String(effectiveMaxLimit) })}
                disabled={data.isFetching}
                title={
                  `Refetch this table with the ${effectiveMaxLimit.toLocaleString()}-row ceiling. ` +
                  (attachedTables.length > 0
                    ? "Attached decoration tables lower the ceiling from "
                      + `${ROW_LIMIT_MAX.toLocaleString()}; detach them to scan further. `
                    : "") +
                  `Takes a few seconds and may slow per-keystroke filtering and sorting.`
                }
              >
                {data.isFetching
                  ? "loading…"
                  : `Load up to ${effectiveMaxLimit.toLocaleString()}`}
              </button>
            )}
            {hasRootIds && (
              <>
                <span className="scope">Open in NGL:</span>
                <button
                  onClick={() =>
                    openSegmentsInNGL(allRootIds, firstRowPosition(rows, positionPrefix) ?? undefined)
                  }
                  disabled={ngl.isPending}
                  title={[
                    limitHit
                      ? `Open the ${allRootIds.length} segments in this loaded slice — additional matching segments may exist beyond the ${rowLimit.toLocaleString()}-row cap.`
                      : `Open all ${allRootIds.length} segments in Neuroglancer`,
                    // Discloses the render/load split and any subsampling.
                    nglScopeTooltip(capForNgl(allRootIds)),
                  ].filter(Boolean).join(" ")}
                >
                  {limitHit ? "all loaded" : "all"} ({allRootIds.length})
                  {limitHit && <span className="partial-flag"> · partial</span>}
                </button>
                {anyFilterActive && filteredRootIds.length !== allRootIds.length && (
                  <button
                    onClick={() =>
                      openSegmentsInNGL(
                        filteredRootIds,
                        firstRowPosition(filteredRows.map((r) => r.original), positionPrefix) ?? undefined,
                      )
                    }
                    disabled={ngl.isPending}
                    title={[
                      `Open ${filteredRootIds.length} filtered-row segments`,
                      nglScopeTooltip(capForNgl(filteredRootIds)),
                    ].filter(Boolean).join(" ")}
                  >
                    filtered ({filteredRootIds.length})
                  </button>
                )}
                <button
                  onClick={() =>
                    openSegmentsInNGL(
                      selectedRootIds,
                      firstRowPosition(selectedScopeRows, positionPrefix) ?? undefined,
                    )
                  }
                  disabled={selectedRootIds.length === 0 || ngl.isPending}
                  title={`Open ${selectedRootIds.length} selected-row segments`}
                >
                  selected ({selectedRootIds.length})
                </button>
              </>
            )}
            {serverModeEngaged && (
              // Run-query button is the explicit commit handle for the
              // server-side filter dispatch. Always visible in server mode
              // (so the user knows the affordance exists) but only enabled
              // when the draft differs from what's been applied — clicking
              // it with no pending changes would just refetch the same
              // request, so we'd rather make that a no-op than confuse.
              <button
                className="run-query"
                onClick={runQuery}
                disabled={!hasPendingFilterChanges || data.isFetching}
                title={
                  hasPendingFilterChanges
                    ? "Apply the current filters as a server query (or press Enter in any filter input)"
                    : "No pending filter changes to apply"
                }
              >
                {data.isFetching && hasPendingFilterChanges ? "running…" : "Run query"}
              </button>
            )}
            <span className="page">
              {filteredCount === rows.length
                ? `${rows.length.toLocaleString()} rows`
                : `${filteredCount.toLocaleString()} of ${rows.length.toLocaleString()} rows`}
            </span>
            <button
              onClick={() => table.previousPage()}
              disabled={!table.getCanPreviousPage()}
              title="Previous page"
            >‹</button>
            <span className="page">
              {table.getState().pagination.pageIndex + 1} / {Math.max(1, table.getPageCount())}
            </span>
            <button
              onClick={() => table.nextPage()}
              disabled={!table.getCanNextPage()}
              title="Next page"
            >›</button>
            {(columnFilters.length > 0 || filterDraft.length > 0 || sorting.length > 0 || selectedRowIds.length > 0) && (
              <button
                onClick={() => {
                  setColumnFilters([]);
                  setFilterDraft([]);
                  setRowSelection({});
                  // One batched URL write. Sorting now lives in `?sort=`, so
                  // clearing filters and clearing sort in two calls would
                  // race and the second would clobber the first.
                  setUrlParams(
                    { [SORT_URL_KEY]: null },
                    { deletePrefixes: serverModeEngaged ? [FILTER_PREFIX] : [] },
                  );
                }}
                title="Clear all filters, sorting, and row selection"
              >
                Reset
              </button>
            )}
          </div>

          {ngl.isError && ngl.error && (
            <p className="error">{ngl.error.message}</p>
          )}

          <div className="partners-scroll">
            <table>
              <thead>
                {/* Top row: group headers spanning their leaf columns —
                    the base table's buckets, then one per attached table.
                    Click toggles collapse for that group. */}
                <tr className="group-row">
                  <th />
                  {table.getHeaderGroups()[0].headers.map((header) => {
                    const meta = header.column.columnDef.meta as
                      | {
                          groupKey?: string;
                          bucket?: Bucket;
                          label?: string;
                          collapsed?: boolean;
                          kind?: "bucket" | "table";
                        }
                      | undefined;
                    const groupKey = meta?.groupKey;
                    const isAttached = meta?.kind === "table";
                    const attachedInfo = isAttached
                      ? decorationByTable[meta!.label ?? ""]
                      : undefined;
                    return (
                      <th
                        key={header.id}
                        colSpan={header.colSpan}
                        className={
                          `group-header group-${meta?.bucket ?? (isAttached ? "attached" : "")}` +
                          `${meta?.collapsed ? " collapsed" : ""} collapsible` +
                          `${attachedInfo?.status === "unavailable" ? " degraded" : ""}`
                        }
                        onClick={groupKey ? () => toggleGroupCollapsed(groupKey) : undefined}
                        title={
                          groupKey
                            ? [
                                meta?.collapsed
                                  ? `${meta.label} — click to expand`
                                  : `${meta?.label} — click to collapse`,
                                attachedInfo ? describeAttached(attachedInfo) : null,
                              ]
                                .filter(Boolean)
                                .join(" · ")
                            : undefined
                        }
                      >
                        {flexRender(header.column.columnDef.header, header.getContext())}
                      </th>
                    );
                  })}
                </tr>
                {/* Second row: leaf columns (sortable). */}
                <tr>
                  <th>
                    <input
                      type="checkbox"
                      checked={table.getIsAllPageRowsSelected()}
                      ref={(el) => {
                        if (el) el.indeterminate = table.getIsSomePageRowsSelected() && !table.getIsAllPageRowsSelected();
                      }}
                      onChange={table.getToggleAllPageRowsSelectedHandler()}
                    />
                  </th>
                  {table.getHeaderGroups()[1].headers.map((header) => {
                    const meta = header.column.columnDef.meta as
                      | { collapsedPlaceholder?: boolean }
                      | undefined;
                    if (meta?.collapsedPlaceholder) {
                      return <th key={header.id} className="collapsed-placeholder" />;
                    }
                    const sort = header.column.getIsSorted();
                    const indicator = sort === "asc" ? " ▲" : sort === "desc" ? " ▼" : "";
                    return (
                      <th key={header.id}>
                        <button
                          className="sortable"
                          onClick={header.column.getToggleSortingHandler()}
                          title={
                            sort === "asc"
                              ? "Sorted ascending — click to sort descending"
                              : sort === "desc"
                                ? "Sorted descending — click to clear sort"
                                : "Click to sort by this column"
                          }
                        >
                          {flexRender(header.column.columnDef.header, header.getContext())}
                          {indicator}
                        </button>
                      </th>
                    );
                  })}
                </tr>
                <tr
                  className="filters-row"
                  // Pressing Enter anywhere in the filter row commits the
                  // current draft as a server query. Cheaper than a per-input
                  // form wrapper (form-in-tr is invalid HTML) and matches the
                  // search-bar UX the user expects.
                  onKeyDown={
                    serverModeEngaged
                      ? (e) => {
                          if (e.key === "Enter" && hasPendingFilterChanges) {
                            e.preventDefault();
                            runQuery();
                          }
                        }
                      : undefined
                  }
                >
                  <th></th>
                  {table.getHeaderGroups()[1].headers.map((header) => {
                    const meta = header.column.columnDef.meta as
                      | { collapsedPlaceholder?: boolean }
                      | undefined;
                    if (meta?.collapsedPlaceholder) {
                      return <th key={`f-${header.id}`} className="collapsed-placeholder" />;
                    }
                    const kind = columnKinds[header.id];
                    // A merged `<table>.<col>` column has NO inline filter.
                    // Its predicates run server-side, post-merge, through
                    // the "Merged filter" menu — a different engine with
                    // different semantics (NA fails every op) and different
                    // persistence (URL + recipe, vs none). Offering a
                    // second, client-only control on the same column that
                    // silently disagrees and vanishes on reload is worse
                    // than offering none, so the cell points at the menu.
                    const isMerged = !isBaseTableColumn(header.id);
                    if (isMerged) {
                      return (
                        <th key={`f-${header.id}`} className="merged-filter-cell">
                          <span
                            className="hint"
                            title={
                              "Filter this column from the “Merged filter” "
                              + "control above. Merged columns are filtered on "
                              + "the server after the join, so the predicate "
                              + "is shareable and survives a reload."
                            }
                          >
                            via Merged filter
                          </span>
                        </th>
                      );
                    }
                    // Substring-in-server-mode is the genuinely-misleading
                    // case (filter only narrows the loaded slice, not the
                    // whole table). One small ⚠ glyph + tooltip is the
                    // entire per-cell disclosure — server-eligible inputs
                    // get nothing extra (the page-level pill already tells
                    // the truth, and badges on every input cluttered the row).
                    const showLocalOnlyWarning =
                      serverModeEngaged
                        && kind
                        && !isServerEligibleColumn(header.id, kind)
                        && !!getFilterValue(header.id);
                    return (
                      <th key={`f-${header.id}`}>
                        <FilterInput
                          kind={kind}
                          options={categoryOptions[header.id]}
                          value={getFilterValue(header.id)}
                          onChange={(v) => setFilterValue(header.id, v)}
                        />
                        {showLocalOnlyWarning && (
                          <span
                            className="filter-local-warning"
                            title={`This filter narrows only the ${rows.length.toLocaleString()} loaded rows; matching rows beyond the cap aren't searched.`}
                            aria-label="filter narrows only the loaded slice"
                          >
                            ⚠
                          </span>
                        )}
                      </th>
                    );
                  })}
                </tr>
              </thead>
              <tbody>
                {table.getRowModel().rows.map((row) => (
                  <tr key={row.id} className={row.getIsSelected() ? "selected" : ""}>
                    <td>
                      <input
                        type="checkbox"
                        checked={row.getIsSelected()}
                        onChange={row.getToggleSelectedHandler()}
                      />
                    </td>
                    {row.getVisibleCells().map((cell) => (
                      <td key={cell.id}>{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

interface RootIdCellProps {
  value: unknown;
  onView: (rid: string) => void;
  /** Single-id NGL handler — the caller is responsible for wrapping this
   *  row's id and position into the multi-id mutation. Accepting a single
   *  id keeps the cell renderer lean and the row-context plumbing in the
   *  factory closure where it belongs. */
  onOpenNGL: (rid: string) => void;
}

/**
 * Cell renderer for `*_root_id` columns. Shows the click-to-copy id followed
 * by two compact action buttons:
 *   - → cross-navigate to the neuron view for this root_id
 *   - ↗ open Neuroglancer with this single segment pinned
 *
 * Empty / null / 0 values render nothing (no actionable id).
 */
function RootIdCell({ value, onView, onOpenNGL }: RootIdCellProps) {
  if (value === null || value === undefined) return null;
  const rid = typeof value === "number" ? String(value) : String(value);
  if (rid === "" || rid === "0") return null;
  return (
    <span className="rootid-cell">
      <CopyableId value={rid} />
      <button
        className="row-action"
        onClick={() => onView(rid)}
        title={`View connectivity for ${rid}`}
        aria-label="View connectivity"
      >→</button>
      <button
        className="row-action"
        onClick={() => onOpenNGL(rid)}
        title={`Open ${rid} in Neuroglancer`}
        aria-label="Open in Neuroglancer"
      >↗</button>
    </span>
  );
}

function filterFnFor(kind: ColumnKind, col: string) {
  if (kind === "category") {
    return (row: { getValue: <T>(id: string) => T }, _id: string, filterValue: unknown) => {
      if (!filterValue) return true;
      const v = row.getValue<unknown>(col);
      const display = v === null || v === undefined ? "(none)" : String(v);
      return display === filterValue;
    };
  }
  if (kind === "number") {
    return (row: { getValue: <T>(id: string) => T }, _id: string, filterValue: unknown) => {
      const range = filterValue as { min?: number; max?: number } | undefined;
      if (!range) return true;
      const v = row.getValue<number>(col);
      if (typeof v !== "number") return false;
      if (range.min !== undefined && v < range.min) return false;
      if (range.max !== undefined && v > range.max) return false;
      return true;
    };
  }
  return (row: { getValue: <T>(id: string) => T }, _id: string, filterValue: unknown) => {
    if (!filterValue) return true;
    const v = row.getValue<unknown>(col);
    const haystack = v === null || v === undefined ? "" : String(v).toLowerCase();
    return haystack.includes(String(filterValue).toLowerCase());
  };
}
