/**
 * Table-browser recipe adapter (`kind: "tables"`).
 *
 * `TABLES_FIELDS` below is the single source of truth for how each piece of
 * `/tables/:name` view state maps onto the URL, in the same spirit as
 * `EXPLORER_FIELDS`: URL-write, URL-read, YAML-coerce and `urlHasContent`
 * all derive from it, so adding a field means editing one table.
 * `adapters.test.ts` locks the round-trip.
 *
 * Two things are structurally different from the other two kinds:
 *
 * 1. **The table name is a path segment**, not a query param, so it is part
 *    of the recipe's identity rather than its overlay. That is why
 *    `openPath` exists as a function on the adapter contract, and why
 *    `parseFromUrl` reads the name out of `meta.extras` — `parseFromUrl`
 *    only sees the query string.
 * 2. **Base-table filters are a prefixed family** (`f_<col>`,
 *    `f_<col>__gte`), not one key. They are stored de-prefixed as raw URL
 *    grammar entries, mirroring `ConnectivityRecipe.cells` being a raw URL
 *    value: it round-trips with no re-encoding, and it fits the backend's
 *    existing list-of-strings cap shape so no new recursion branch is
 *    needed in `services/recipes.py`.
 */
import { JSON_SCHEMA, dump as yamlDump } from "js-yaml";

import type { Recipe, TablesRecipe, TablesState } from "../../api/types";
import { FILTER_PREFIX } from "../../components/tableRowsUrl";
import type { RecipeDiffSummary, RecipeKindAdapter, RecipeMeta } from "./types";

type TablesFieldKind = "str" | "int" | "csv" | "prefixed-params";

interface TablesField {
  state: keyof TablesState;
  /** Single URL key. Absent for `table` (a path segment) and for
   *  `filters` (a prefixed family — see `urlPrefix`). */
  url?: string;
  /** Prefix owning a whole family of URL keys. */
  urlPrefix?: string;
  kind: TablesFieldKind;
}

/** THE source of truth. Order is the on-disk / diff order. */
export const TABLES_FIELDS: readonly TablesField[] = [
  { state: "table", kind: "str" }, // path segment; no url
  { state: "decoration_tables", url: "dec", kind: "csv" },
  { state: "dec_filter", url: "dec_filter", kind: "str" },
  { state: "filters", urlPrefix: FILTER_PREFIX, kind: "prefixed-params" },
  { state: "sort", url: "sort", kind: "csv" },
  { state: "coll", url: "coll", kind: "csv" },
  { state: "limit", url: "limit", kind: "int" },
];

/** Keys this kind owns outright, cleared before a recipe is written so a
 *  recipe with no `sort` clears a dangling `?sort=`. */
function ownedKeys(): string[] {
  return TABLES_FIELDS.map((f) => f.url).filter((u): u is string => Boolean(u));
}

/** Read the `f_*` family as sorted `<col>=<value>` entries.
 *
 *  Sorted so the round-trip is deterministic: URLSearchParams preserves
 *  insertion order, which would otherwise make an identical filter set
 *  serialize two different ways and defeat the round-trip test.
 */
function readPrefixed(params: URLSearchParams, prefix: string): string[] {
  const out: string[] = [];
  for (const [k, v] of params.entries()) {
    if (k.startsWith(prefix)) {
      const stripped = k.slice(prefix.length);
      if (stripped) out.push(`${stripped}=${v}`);
    }
  }
  out.sort();
  return out;
}

function writePrefixed(
  params: URLSearchParams, prefix: string, entries: string[] | undefined,
): void {
  for (const k of [...params.keys()]) {
    if (k.startsWith(prefix)) params.delete(k);
  }
  for (const entry of entries ?? []) {
    const eq = entry.indexOf("=");
    if (eq <= 0) continue; // malformed; drop rather than write a junk key
    params.set(`${prefix}${entry.slice(0, eq)}`, entry.slice(eq + 1));
  }
}

function readField(params: URLSearchParams, field: TablesField): unknown {
  if (field.urlPrefix) return readPrefixed(params, field.urlPrefix);
  if (!field.url) return undefined;
  const raw = params.get(field.url);
  if (raw === null || raw === "") return field.kind === "csv" ? [] : undefined;
  switch (field.kind) {
    case "csv":
      return raw.split(",").filter(Boolean);
    case "int": {
      const n = Number(raw);
      return Number.isFinite(n) ? Math.floor(n) : undefined;
    }
    default:
      return raw;
  }
}

function writeField(
  params: URLSearchParams, field: TablesField, value: unknown,
): void {
  if (field.urlPrefix) {
    writePrefixed(params, field.urlPrefix, value as string[] | undefined);
    return;
  }
  if (!field.url) return;
  if (value === undefined || value === null || value === "") return;
  if (Array.isArray(value)) {
    if (value.length === 0) return;
    params.set(field.url, value.join(","));
    return;
  }
  params.set(field.url, String(value));
}

/** Build `TablesState` from a URL plus the table name from extras. */
function stateFromParams(params: URLSearchParams, table: string): TablesState {
  const state: Record<string, unknown> = { table };
  for (const field of TABLES_FIELDS) {
    if (field.state === "table") continue;
    const value = readField(params, field);
    if (value === undefined) continue;
    if (Array.isArray(value) && value.length === 0) continue;
    state[field.state] = value;
  }
  return state as unknown as TablesState;
}

function tableFromExtras(meta: RecipeMeta): string {
  const t = meta.extras?.table;
  return typeof t === "string" ? t : "";
}

function stripUndefined(o: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(o)) {
    if (v === undefined || v === null) continue;
    if (Array.isArray(v) && v.length === 0) continue;
    out[k] = v;
  }
  return out;
}

export const tablesAdapter: RecipeKindAdapter<TablesRecipe> = {
  kind: "tables",

  // The one path-parameterized kind — hence `openPath` on the contract.
  openPath: (recipe) => `/tables/${encodeURIComponent(recipe.tables.table)}`,

  parseFromUrl(params, meta) {
    return {
      id: meta.id,
      title: meta.title,
      description: meta.description ?? null,
      kind: "tables",
      tables: stateFromParams(params, tableFromExtras(meta)),
    };
  },

  urlHasContent(params, meta) {
    // No table ⇒ nothing to open, so nothing worth saving. This is also
    // what keeps `useSessionRecipe("tables")` inert on routes that aren't
    // a specific table.
    if (!tableFromExtras(meta ?? { id: "", title: "" })) return false;
    for (const field of TABLES_FIELDS) {
      const value = readField(params, field);
      if (Array.isArray(value) ? value.length > 0 : value !== undefined) {
        return true;
      }
    }
    return false;
  },

  applyToParams(prev, recipe) {
    const next = new URLSearchParams(prev);
    // Clear every owned key and the whole filter family first: applying a
    // recipe for table B while sitting on table A must not leave A's
    // filters behind, and a recipe with no `sort` must clear a dangling one.
    for (const key of ownedKeys()) next.delete(key);
    writePrefixed(next, FILTER_PREFIX, []);
    for (const field of TABLES_FIELDS) {
      writeField(next, field, recipe.tables[field.state]);
    }
    return next;
  },

  buildOpenParams(ds, recipe, mv) {
    const params = new URLSearchParams();
    params.set("ds", ds);
    if (mv) params.set("mv", mv);
    return tablesAdapter.applyToParams(params, recipe);
  },

  hasNavContext(prev) {
    // The table name comes from the recipe, so `?ds=` is the only
    // navigation precondition — same rule as the explorer.
    return Boolean(prev.get("ds"));
  },

  toYaml(recipe) {
    return yamlDump(
      {
        version: 1,
        kind: recipe.kind,
        id: recipe.id,
        title: recipe.title,
        description: recipe.description ?? undefined,
        tables: stripUndefined(recipe.tables as unknown as Record<string, unknown>),
      },
      { schema: JSON_SCHEMA, sortKeys: false, lineWidth: 120 },
    );
  },

  fromYaml(parsed, meta) {
    if (!parsed || typeof parsed !== "object") return null;
    const doc = parsed as Record<string, unknown>;
    if (doc.kind !== "tables") return null;
    const raw = doc.tables;
    if (!raw || typeof raw !== "object") return null;
    const src = raw as Record<string, unknown>;
    const table = typeof src.table === "string" ? src.table : "";
    // A tables recipe with no table cannot be opened; refuse rather than
    // import something that dead-ends on apply.
    if (!table) return null;

    const state: Record<string, unknown> = { table };
    for (const field of TABLES_FIELDS) {
      if (field.state === "table") continue;
      const value = src[field.state];
      if (value === undefined || value === null) continue;
      switch (field.kind) {
        case "csv":
        case "prefixed-params":
          if (Array.isArray(value)) {
            state[field.state] = value.filter((v): v is string => typeof v === "string");
          }
          break;
        case "int":
          if (typeof value === "number" && Number.isFinite(value)) {
            state[field.state] = Math.floor(value);
          }
          break;
        default:
          if (typeof value === "string") state[field.state] = value;
      }
    }
    return {
      id: typeof doc.id === "string" ? doc.id : meta.id,
      title: typeof doc.title === "string" ? doc.title : meta.title,
      description:
        typeof doc.description === "string" ? doc.description : meta.description ?? null,
      kind: "tables",
      tables: state as unknown as TablesState,
    };
  },

  diff(prev, recipe): RecipeDiffSummary {
    const lines: string[] = [];
    const s = recipe.tables;

    // `diff` only receives the query string, so it cannot tell whether the
    // *current* table differs from the recipe's. Stating the destination
    // unconditionally is the honest compromise — it is the one change the
    // user most needs to see coming, since it navigates.
    lines.push(`open table ${s.table}`);

    const prevDec = (prev.get("dec") ?? "").split(",").filter(Boolean);
    const nextDec = s.decoration_tables ?? [];
    const added = nextDec.filter((d) => !prevDec.includes(d)).length;
    const removed = prevDec.filter((d) => !nextDec.includes(d)).length;
    if (added) lines.push(`+${added} attached table(s)`);
    if (removed) lines.push(`−${removed} attached table(s)`);

    const prevFilters = readPrefixed(prev, FILTER_PREFIX);
    const nextFilters = s.filters ?? [];
    if (prevFilters.join(",") !== nextFilters.join(",")) {
      lines.push(
        nextFilters.length > 0
          ? `${nextFilters.length} column filter(s)`
          : "clear column filters",
      );
    }

    if ((prev.get("dec_filter") ?? "") !== (s.dec_filter ?? "")) {
      lines.push("merged-column filter changed");
    }
    if ((prev.get("sort") ?? "") !== (s.sort ?? []).join(",")) {
      lines.push("sort changed");
    }

    return {
      headline: `${lines.length} change${lines.length === 1 ? "" : "s"} to apply`,
      lines,
    };
  },
};

/** Narrow a `Recipe` to the tables arm. */
export function isTablesRecipe(r: Recipe): r is TablesRecipe {
  return r.kind === "tables";
}
