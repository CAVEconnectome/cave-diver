/**
 * Pure URL codecs and derived state for the table browser (`/tables/:name`).
 *
 * Extracted from `TableRowsView.tsx` for two reasons. The obvious one is
 * testability — the view is a thousand-line component and none of this was
 * reachable from a test. The load-bearing one is `completenessFor`: the
 * completeness pill is the view's scientific disclosure ("is this every
 * matching row, or just the first chunk?"), and a wrong answer there is
 * silently misleading rather than visibly broken.
 *
 * Everything here is pure: same input, same output, no React, no storage.
 */
import type { ColumnFiltersState, SortingState } from "@tanstack/react-table";

import {
  filterValueFromParams,
  isServerEligibleColumn,
  type ColumnKind,
} from "./tableColumns";

/** Prefix for per-column base-table filter params (`?f_cell_type=5P`).
 *
 *  Prefixed so a filter can never collide with a reserved query param
 *  (`limit`, `dec`, `sort`, ...). The prefix is stripped before the value
 *  rides along on the `/rows` request, where the bare column name is what
 *  `parse_filters` expects.
 *
 *  Merged (attached-table) filters do NOT live here — they use the
 *  `<table>.<col>:<op>:<val>` clause grammar in `?dec_filter=`, because
 *  they run post-merge in pandas rather than pre-cap in SQL and because
 *  that grammar can express `nonnull`/`null`, which this one cannot. */
export const FILTER_PREFIX = "f_";

/** Sort spec (`?sort=num_syn:desc,cell_type:asc`). */
export const SORT_URL_KEY = "sort";

/** Collapsed header groups (`?coll=demoted,proofreading_status`). */
export const COLLAPSED_URL_KEY = "coll";

/** Reserved `?coll=` value meaning "explicitly nothing collapsed."
 *
 *  Needed because an *absent* `coll` means "use the defaults" (which
 *  collapse the bookkeeping group), so the empty string can't express
 *  "the user expanded everything" — it's indistinguishable from absent. */
export const COLLAPSED_NONE_SENTINEL = "-";

/**
 * Whether a column belongs to the base table (as opposed to an attached
 * decoration table).
 *
 * Merged columns are `<table>.<col>`; CAVE column names cannot contain
 * dots, so the dot is the discriminator. This gates the `f_*` family: a
 * merged column must never be written as an `f_` param, because that param
 * is forwarded to the backend as a *base-table* filter and
 * `parse_filters`' `_FILTER_KEY_PATTERN` rejects dotted names outright —
 * the request would 422 `invalid_filter`.
 *
 * Merged-column predicates travel separately, in `?dec_filter=`, and are
 * applied post-merge on the server.
 */
export function isBaseTableColumn(col: string): boolean {
  return !col.includes(".");
}

/**
 * Read `f_*` params into the dict the `/rows` endpoint expects, with the
 * prefix stripped and ready to ride along as `?col=val` / `?col__gte=N`.
 */
export function readFilterParamsForApi(
  searchParams: URLSearchParams,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of searchParams.entries()) {
    if (k.startsWith(FILTER_PREFIX)) {
      const stripped = k.slice(FILTER_PREFIX.length);
      if (stripped) out[stripped] = v;
    }
  }
  return out;
}

/**
 * Canonical string identity of the request-affecting URL state.
 *
 * The view hydrates its TanStack filter state *from* the URL. That has to
 * happen whenever the URL changes from outside the component (applying a
 * recipe, a back-button, a shared link) but must NOT re-run on a
 * self-initiated commit, which would fight the user's own edit. Comparing
 * this signature distinguishes the two: a self-commit produces the same
 * signature it just wrote, so the effect no-ops.
 *
 * Sorted so key order in the URL is not significant.
 */
export function filterSignature(searchParams: URLSearchParams): string {
  const parts: string[] = [];
  for (const [k, v] of searchParams.entries()) {
    if (k.startsWith(FILTER_PREFIX)) parts.push(`${k}=${v}`);
  }
  parts.sort();
  return parts.join("&");
}

/** True when the URL carries at least one base-table filter param. */
export function hasFilterParams(searchParams: URLSearchParams): boolean {
  for (const k of searchParams.keys()) {
    if (k.startsWith(FILTER_PREFIX)) return true;
  }
  return false;
}

/**
 * Hydrate TanStack `ColumnFiltersState` from `f_*` params, decoding each
 * value by its column's inferred kind.
 *
 * Skips substring kinds (they never round-trip via URL) and unknown columns
 * — defensive, so a shared link naming a column this table no longer has
 * fails silent rather than throwing.
 */
export function hydrateColumnFiltersFromUrl(
  searchParams: URLSearchParams,
  columnNames: string[],
  columnKinds: Record<string, ColumnKind>,
): ColumnFiltersState {
  // Build a de-prefixed view so `filterValueFromParams` (which expects bare
  // keys) can consume it.
  const stripped = new URLSearchParams();
  for (const [k, v] of searchParams.entries()) {
    if (k.startsWith(FILTER_PREFIX)) {
      const u = k.slice(FILTER_PREFIX.length);
      if (u) stripped.append(u, v);
    }
  }
  const next: ColumnFiltersState = [];
  for (const c of columnNames) {
    const kind = columnKinds[c];
    if (!kind || !isBaseTableColumn(c) || !isServerEligibleColumn(c, kind)) continue;
    const value = filterValueFromParams(c, kind, stripped);
    if (value !== undefined) next.push({ id: c, value });
  }
  return next;
}

// ----- sort ---------------------------------------------------------------

/**
 * Encode TanStack sort state as `<col>:asc|desc[,...]`, or null when empty.
 *
 * Colons and commas can't occur in CAVE column names, so a merged
 * `<table>.<col>` id needs no escaping.
 */
export function encodeSort(sorting: SortingState): string | null {
  if (sorting.length === 0) return null;
  return sorting.map((s) => `${s.id}:${s.desc ? "desc" : "asc"}`).join(",");
}

/**
 * Parse `?sort=`. Unknown columns are dropped (a shared link may name a
 * column this table no longer has); a malformed direction defaults to asc.
 */
export function parseSort(raw: string | null, knownColumns?: string[]): SortingState {
  if (!raw) return [];
  const known = knownColumns ? new Set(knownColumns) : null;
  const out: SortingState = [];
  const seen = new Set<string>();
  for (const clause of raw.split(",")) {
    const trimmed = clause.trim();
    if (!trimmed) continue;
    const i = trimmed.lastIndexOf(":");
    const id = i >= 0 ? trimmed.slice(0, i) : trimmed;
    const dir = i >= 0 ? trimmed.slice(i + 1) : "";
    if (!id || seen.has(id)) continue;
    if (known && !known.has(id)) continue;
    seen.add(id);
    out.push({ id, desc: dir === "desc" });
  }
  return out;
}

// ----- collapsed groups ---------------------------------------------------

/**
 * Encode the collapsed-group set for `?coll=`.
 *
 * Returns the sentinel for an empty set so "the user expanded everything"
 * survives a round-trip; absent would be read back as "use the defaults."
 * Sorted for a stable URL.
 */
export function encodeCollapsed(collapsed: Set<string>): string {
  if (collapsed.size === 0) return COLLAPSED_NONE_SENTINEL;
  return [...collapsed].sort().join(",");
}

/**
 * Parse `?coll=`. Absent (null) yields `defaults`; the sentinel yields an
 * empty set; anything else is the explicit set.
 */
export function parseCollapsed(
  raw: string | null,
  defaults: Iterable<string>,
): Set<string> {
  if (raw === null) return new Set(defaults);
  if (raw === COLLAPSED_NONE_SENTINEL) return new Set();
  const parts = raw.split(",").map((s) => s.trim()).filter(Boolean);
  // An empty/garbage value is treated as absent rather than as "expand
  // everything" — the sentinel is the only way to say that.
  if (parts.length === 0) return new Set(defaults);
  return new Set(parts);
}

// ----- completeness -------------------------------------------------------

export type CompletenessState =
  | "complete"
  | "partial-unfiltered"
  | "partial-filtered"
  | "partial-scanned";

export interface Completeness {
  state: CompletenessState;
  label: string;
  tooltip: string;
  /** True for every state that is not fully trustworthy as an exact count.
   *  Drives the amber styling and the "narrow further" affordances. */
  partial: boolean;
  /** Set when an attached table failed to load. Orthogonal to `partial`:
   *  the row set may be complete while a merged *column* is missing. */
  degraded: boolean;
}

export interface CompletenessInput {
  /** The base scan hit the row cap, so rows exist beyond what was read.
   *  Derived server-side from `scanned_count >= limit` — NOT from
   *  `row_count`, which post-merge filtering makes a weaker claim. */
  limitHit: boolean;
  /** At least one base-table (SQL-side, pre-cap) filter is active. */
  hasBaseFilter: boolean;
  /** At least one merged-column predicate ran (post-merge, post-cap). */
  postMergeFiltered?: boolean;
  /** Rows handed to the client (post-filter). */
  rowCount: number;
  /** Rows the base query returned (pre-filter). Falls back to `rowCount`
   *  for a response that predates the field. */
  scannedCount?: number;
  /** The row cap the server actually applied — read from the response's
   *  echoed `limit`, never recomputed client-side. Attaching decoration
   *  tables lowers it, so a client-side value would quote the wrong number
   *  in the very disclosure that exists to be trustworthy. */
  limit: number;
  /** What the client asked for, when it differs from `limit`. Present only
   *  when the server clamped. */
  requestedLimit?: number;
  /** True when decoration tables are attached — the only reason the cap is
   *  lowered today, and the thing the user needs told, because attaching
   *  can turn a complete result partial with no other visible cause. */
  hasAttachments?: boolean;
  /** True when a client-only filter is narrowing the displayed rows. Such
   *  a filter runs over the loaded slice only, so it never improves
   *  completeness — but it does change what `rowCount` counts. */
  clientFiltered?: boolean;
  /** Rollup from the decoration merge. `degraded` means an attached table
   *  could not be loaded. */
  decorationStatus?: "fresh" | "stale" | "degraded";
}

/**
 * Derive the completeness pill from the response.
 *
 * This is the view's scientific disclosure, so each branch states exactly
 * what is and isn't known. Two *independent* axes of incompleteness, never
 * conflated:
 *
 * 1. **Scan cap** — `limitHit`. Rows beyond the cap were never read.
 * 2. **Merge coverage** — `decorationStatus === "degraded"`. A merged
 *    column is missing for reasons unrelated to the data.
 *
 * The four row states:
 *
 * - `complete` — every matching row is loaded and `rowCount` is exact.
 * - `partial-unfiltered` — the table is bigger than the cap; this is the
 *   first `rowCount` rows of an unknown larger total.
 * - `partial-filtered` — a base filter matched at least `rowCount` rows and
 *   the *filtered* scan still hit the cap, so more may exist. `rowCount` is
 *   a genuine lower bound.
 * - `partial-scanned` — a merged predicate ran against a capped scan.
 *   `rowCount` is **not even a lower bound** on the base filter's matches,
 *   because the predicate was applied after truncation. The remedy is
 *   narrowing the *base* filter (which runs before the cap) or raising it;
 *   narrowing the merged predicate cannot pull rows past the cap.
 */
export function completenessFor({
  limitHit,
  hasBaseFilter,
  postMergeFiltered = false,
  rowCount,
  scannedCount,
  limit,
  requestedLimit,
  hasAttachments = false,
  clientFiltered = false,
  decorationStatus,
}: CompletenessInput): Completeness {
  const n = rowCount.toLocaleString();
  const cap = limit.toLocaleString();
  const scanned = (scannedCount ?? rowCount).toLocaleString();
  const degraded = decorationStatus === "degraded";
  const degradedNote = degraded
    ? " An attached table could not be loaded, so its columns are omitted " +
      "rather than shown blank."
    : "";
  // Attaching tables lowers the row cap server-side. Without saying so, a
  // view that was complete a moment ago becomes partial with no visible
  // cause — the user reasonably concludes the data changed.
  const clampNote =
    hasAttachments && requestedLimit !== undefined && requestedLimit > limit
      ? ` The cap dropped from ${requestedLimit.toLocaleString()} to ${cap} ` +
        "because decoration tables are attached; detach them to scan further."
      : "";

  if (!limitHit) {
    const filtered = hasBaseFilter || postMergeFiltered || clientFiltered;
    return {
      state: "complete",
      label: filtered ? "complete (filtered)" : "complete",
      tooltip:
        (filtered
          ? `Every matching row for the current filter is loaded (${n} rows).`
          : `Every row of this table is loaded (${n} rows).`) + degradedNote,
      partial: false,
      degraded,
    };
  }

  if (postMergeFiltered) {
    return {
      state: "partial-scanned",
      label: `partial — ${n} of first ${scanned} scanned`,
      tooltip:
        `A merged-column filter was matched against the first ${scanned} ` +
        `rows of this table; rows beyond the ${cap}-row cap were never ` +
        `scanned, so ${n} is not a lower bound on the total. Narrow a ` +
        `base-table column (applied on the server, before the cap) or ` +
        `raise the cap.` + clampNote + degradedNote,
      partial: true,
      degraded,
    };
  }

  if (hasBaseFilter) {
    return {
      state: "partial-filtered",
      label: `partial — ${n} matches`,
      tooltip:
        `The current filter matches at least ${n} rows, ` +
        `but more may exist beyond the ${cap}-row cap. ` +
        `Narrow further to see all matches.` + clampNote + degradedNote,
      partial: true,
      degraded,
    };
  }

  return {
    state: "partial-unfiltered",
    label: `partial — ${n} of many`,
    tooltip:
      `This table is larger than the ${cap}-row cap; ` +
      `you're seeing the first ${n}. ` +
      `Apply a column filter to narrow on the server.` + clampNote + degradedNote,
    partial: true,
    degraded,
  };
}
