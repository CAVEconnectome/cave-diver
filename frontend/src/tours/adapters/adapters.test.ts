/**
 * Round-trip tests for the recipe adapters — the interface layer that
 * carries saved-view state between /explore and /neuron.
 *
 * Core invariant: a recipe survives URL -> recipe -> URL (and, for the
 * explorer, YAML -> recipe -> YAML) unchanged. The explorer adapter's
 * field set is driven by one descriptor table (EXPLORER_FIELDS); these
 * tests populate every field at once so a dropped field fails loudly
 * and names itself in the diff.
 */
import { describe, it, expect } from "vitest";
import { load as yamlLoad } from "js-yaml";

import { explorerAdapter } from "./explorerAdapter";
import { connectivityAdapter } from "./connectivityAdapter";
import { tablesAdapter } from "./tablesAdapter";
import { ALL_KINDS, adapterFor, adapterForRecipe } from "./registry";
import type { ConnectivityRecipe, ExplorerRecipe, TablesRecipe } from "../../api/types";

const META = {
  id: "personal-test-0001",
  title: "Test recipe",
  description: "desc",
};

// An explorer recipe with every URL-backed field set to a distinct
// non-default value, plus a Selection bag. If any adapter path drops a
// field, the round-trip `toEqual` names it.
const FULL_EXPLORER: ExplorerRecipe = {
  id: META.id,
  title: META.title,
  description: META.description,
  kind: "explorer",
  explorer: {
    ft: "feature_table_v1",
    emb: "umap_2d",
    decoration_tables: ["cell_type", "proofreading"],
    cells: "cell_type.cell_type:eq:5P",
    scope_mode: "hide",
    sel_filters: ["cell_type.cell_type:eq:5P", "proofreading.status:eq:done"],
    x: "umap_0",
    y: "umap_1",
    color: "cell_type.cell_type",
    size: "n_syn",
    cmap: "viridis",
    color_min: 0,
    color_max: 12.5,
    color_center: 6,
    size_min: 2,
    size_max: 18,
    size_data_min: 1,
    size_data_max: 400,
    growth_space: "pca",
    growth_variance: 0.9,
    growth_reduction: "mahalanobis",
    growth_threshold: 0.25,
    growth_features: ["umap_0", "umap_1", "umap_2"],
    growth_topn: 25,
    selection: ["100001", "100002", "100003"],
  },
};

describe("explorerAdapter round-trip", () => {
  it("URL round-trip preserves every explorer field", () => {
    let captured: Record<string, unknown> | undefined;
    const params = explorerAdapter.applyToParams(
      new URLSearchParams(),
      FULL_EXPLORER,
      (extras) => {
        captured = extras;
      },
    );
    const back = explorerAdapter.parseFromUrl(params, {
      ...META,
      extras: { selection: (captured?.selection as string[]) ?? [] },
    });
    expect(back).toEqual(FULL_EXPLORER);
  });

  it("YAML round-trip preserves every explorer field", () => {
    const yaml = explorerAdapter.toYaml(FULL_EXPLORER);
    const parsed = yamlLoad(yaml) as Record<string, unknown>;
    expect(parsed.version).toBe(1);
    expect(parsed.id).toBe(FULL_EXPLORER.id);
    const back = explorerAdapter.fromYaml(parsed, META);
    expect(back).toEqual(FULL_EXPLORER);
  });

  it("an empty explorer recipe round-trips to the normalized empty form", () => {
    const empty: ExplorerRecipe = {
      id: META.id,
      title: META.title,
      description: META.description,
      kind: "explorer",
      explorer: { selection: [] },
    };
    let captured: Record<string, unknown> | undefined;
    const params = explorerAdapter.applyToParams(
      new URLSearchParams(),
      empty,
      (extras) => {
        captured = extras;
      },
    );
    const back = explorerAdapter.parseFromUrl(params, {
      ...META,
      extras: { selection: (captured?.selection as string[]) ?? [] },
    });
    // stateFromParams fills every field — null for absent scalars, [] for lists.
    expect(back.explorer.ft).toBeNull();
    expect(back.explorer.decoration_tables).toEqual([]);
    expect(back.explorer.selection).toEqual([]);
  });
});

describe("connectivityAdapter round-trip", () => {
  const recipe: ConnectivityRecipe = {
    id: META.id,
    title: META.title,
    description: META.description,
    kind: "connectivity",
    decoration_tables: ["cell_type", "proofreading"],
    plots: [],
    cells: "cell_type.cell_type:eq:5P",
    hide: ["col_a", "col_b"],
    show: ["col_c"],
    coll: ["group_x"],
  };

  it("URL round-trip preserves decoration_tables, cells, hide, show, coll", () => {
    const params = connectivityAdapter.applyToParams(new URLSearchParams(), recipe);
    const back = connectivityAdapter.parseFromUrl(params, META);
    expect(back.kind).toBe("connectivity");
    expect(back.decoration_tables).toEqual(recipe.decoration_tables);
    expect(back.cells).toBe(recipe.cells);
    expect(back.hide).toEqual(recipe.hide);
    expect(back.show).toEqual(recipe.show);
    expect(back.coll).toEqual(recipe.coll);
  });

  it("exports the one-file deployment recipe format", () => {
    const parsed = yamlLoad(connectivityAdapter.toYaml(recipe)) as Record<string, unknown>;
    expect(parsed.version).toBe(1);
    expect(parsed.kind).toBe("connectivity");
    expect(parsed.id).toBe(recipe.id);
    expect(parsed).not.toHaveProperty("recipes");
  });
});

// --- tables kind ------------------------------------------------------------
//
// Same contract as the explorer's, with two structural differences that the
// tests below target directly: the table name is a *path segment* carried
// through `meta.extras` rather than the query string, and the base-table
// filters are a *prefixed family* (`f_*`) rather than one key.

const FULL_TABLES: TablesRecipe = {
  id: META.id,
  title: META.title,
  description: META.description,
  kind: "tables",
  tables: {
    table: "proofreading_status_and_strategy",
    decoration_tables: ["aibs_metamodel_celltypes_v661", "nucleus_neuron_svm"],
    dec_filter: "aibs_metamodel_celltypes_v661.cell_type:eq:23P",
    // Raw URL grammar, de-prefixed, sorted (the adapter reads them sorted).
    filters: ["status_axon=true", "volume__gte=300"],
    sort: ["aibs_metamodel_celltypes_v661.volume:desc", "id:asc"],
    coll: ["demoted", "supervoxel"],
    limit: 50000,
  },
};

const TABLES_META = { ...META, extras: { table: FULL_TABLES.tables.table } };

describe("tablesAdapter round-trip", () => {
  it("survives recipe -> URL -> recipe unchanged", () => {
    const params = tablesAdapter.applyToParams(new URLSearchParams(), FULL_TABLES);
    expect(tablesAdapter.parseFromUrl(params, TABLES_META)).toEqual(FULL_TABLES);
  });

  it("survives YAML -> recipe -> YAML unchanged", () => {
    const yaml = tablesAdapter.toYaml(FULL_TABLES);
    const back = tablesAdapter.fromYaml(yamlLoad(yaml), TABLES_META);
    expect(back).toEqual(FULL_TABLES);
  });

  it("writes the base filters back under the f_ prefix", () => {
    const params = tablesAdapter.applyToParams(new URLSearchParams(), FULL_TABLES);
    expect(params.get("f_status_axon")).toBe("true");
    expect(params.get("f_volume__gte")).toBe("300");
    // ...and the merged predicate stays in its own key, not the family.
    expect(params.get("dec_filter")).toBe(FULL_TABLES.tables.dec_filter);
    expect(params.get("f_aibs_metamodel_celltypes_v661.cell_type")).toBeNull();
  });

  it("reads the filter family in a stable order", () => {
    // URLSearchParams preserves insertion order, so an unsorted read would
    // let one filter set serialize two ways and defeat the round-trip.
    const a = new URLSearchParams("f_b=2&f_a=1");
    const b = new URLSearchParams("f_a=1&f_b=2");
    expect(tablesAdapter.parseFromUrl(a, TABLES_META).tables.filters).toEqual(
      tablesAdapter.parseFromUrl(b, TABLES_META).tables.filters,
    );
  });

  it("opens the path-parameterized route", () => {
    expect(tablesAdapter.openPath(FULL_TABLES)).toBe(
      "/tables/proofreading_status_and_strategy",
    );
  });

  it("percent-encodes an odd table name in the path", () => {
    const odd: TablesRecipe = {
      ...FULL_TABLES,
      tables: { ...FULL_TABLES.tables, table: "weird name/v2" },
    };
    expect(tablesAdapter.openPath(odd)).toBe("/tables/weird%20name%2Fv2");
  });

  it("clears another table's filters when applied in place", () => {
    // Applying a recipe for table B while sitting on table A must not leave
    // A's filters or sort behind — they name columns B may not have.
    const prev = new URLSearchParams(
      "ds=minnie&f_old_col=x&sort=old_col:asc&dec=stale_table",
    );
    const next = tablesAdapter.applyToParams(prev, FULL_TABLES);
    expect(next.get("f_old_col")).toBeNull();
    expect(next.get("sort")).toBe(FULL_TABLES.tables.sort!.join(","));
    expect(next.get("dec")).toBe(FULL_TABLES.tables.decoration_tables!.join(","));
    // Unowned keys survive.
    expect(next.get("ds")).toBe("minnie");
  });

  it("clears a dangling key when the recipe omits that field", () => {
    const bare: TablesRecipe = {
      ...FULL_TABLES,
      tables: { table: FULL_TABLES.tables.table },
    };
    const prev = new URLSearchParams("sort=a:asc&dec=t&dec_filter=t.c:eq:1&coll=demoted");
    const next = tablesAdapter.applyToParams(prev, bare);
    for (const key of ["sort", "dec", "dec_filter", "coll"]) {
      expect(next.get(key)).toBeNull();
    }
  });

  it("has no content without a table name in extras", () => {
    // Which is what keeps `useSessionRecipe("tables")` inert on routes that
    // aren't a specific table.
    const params = new URLSearchParams("dec=t&sort=a:asc");
    expect(tablesAdapter.urlHasContent(params, { id: "x", title: "y" })).toBe(false);
    expect(tablesAdapter.urlHasContent(params, TABLES_META)).toBe(true);
  });

  it("has no content for ds/mv alone", () => {
    expect(
      tablesAdapter.urlHasContent(new URLSearchParams("ds=minnie&mv=1300"), TABLES_META),
    ).toBe(false);
  });

  it("refuses YAML with no table", () => {
    // A tables recipe with no table dead-ends on apply, so reject at import.
    const yaml = "version: 1\nkind: tables\nid: personal-x\ntitle: T\ntables: {}\n";
    expect(tablesAdapter.fromYaml(yamlLoad(yaml), TABLES_META)).toBeNull();
  });

  it("refuses YAML of another kind", () => {
    const yaml = "version: 1\nkind: explorer\nid: personal-x\ntitle: T\nexplorer: {}\n";
    expect(tablesAdapter.fromYaml(yamlLoad(yaml), TABLES_META)).toBeNull();
  });

  it("names the destination table in its diff", () => {
    // `diff` only sees the query string, so it cannot know whether the
    // current table differs — it states the destination unconditionally.
    const summary = tablesAdapter.diff(new URLSearchParams("ds=minnie"), FULL_TABLES);
    expect(summary.lines[0]).toBe("open table proofreading_status_and_strategy");
  });

  it("is reachable through the registry", () => {
    expect(adapterFor("tables")).toBe(tablesAdapter);
    expect(adapterForRecipe(FULL_TABLES)).toBe(tablesAdapter);
    expect(ALL_KINDS).toContain("tables");
  });
});
