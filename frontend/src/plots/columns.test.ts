/**
 * Column taxonomy: the single source of truth that plot pickers and table
 * filters both read (`columns.ts`), plus the two thin mappers layered on it
 * (`profileToFilterKind` for filter widgets, `classifyColumn` for the legacy
 * AnalyticsRail bar/histogram chooser).
 *
 * The vocabulary tiers (≤10 palette / 11–30 greyscale / >30 string for
 * non-numeric; ≤30 discrete / >30 continuous for numeric) mirror the
 * backend's `_HUE_*_MAX` hue policy. These tests pin the tier boundaries,
 * the id-shaped / hand-pinned overrides, the numeric-detection rule
 * (`typeof === "number"`, so stringly-typed numbers stay categorical), and
 * the `suitableFor` channel flags that drive every picker's enable state.
 */
import { describe, it, expect } from "vitest";

import {
  classify,
  profileToFilterKind,
  PALETTE_MAX_CARDINALITY,
  CATEGORICAL_MAX_CARDINALITY,
} from "./columns";
import { classifyColumn } from "./vizColumns";

/** Build N rows where column `col` cycles through `values`. */
function rowsOf(col: string, values: unknown[]): Record<string, unknown>[] {
  return values.map((v) => ({ [col]: v }));
}

/** N rows with `count` distinct non-numeric labels (label_0 … label_{count-1}). */
function distinctStrings(col: string, count: number): Record<string, unknown>[] {
  return Array.from({ length: count }, (_, i) => ({ [col]: `label_${i}` }));
}

/** N rows with `count` distinct numbers (0 … count-1). */
function distinctNumbers(col: string, count: number): Record<string, unknown>[] {
  return Array.from({ length: count }, (_, i) => ({ [col]: i }));
}

// ----- non-numeric vocabulary tiers ------------------------------------------

describe("classify — non-numeric tiers", () => {
  it("≤10 distinct non-numeric → categorical-palette", () => {
    const p = classify("ct", rowsOf("ct", ["a", "b", "c", "a", "b"]));
    expect(p.vocabulary).toBe("categorical-palette");
    expect(p.cardinality).toBe(3);
    expect(p.isNumeric).toBe(false);
  });

  it("exactly PALETTE_MAX_CARDINALITY distinct → still palette (boundary)", () => {
    const p = classify("ct", distinctStrings("ct", PALETTE_MAX_CARDINALITY));
    expect(p.vocabulary).toBe("categorical-palette");
  });

  it("one past the palette ceiling → categorical-greyscale", () => {
    const p = classify("ct", distinctStrings("ct", PALETTE_MAX_CARDINALITY + 1));
    expect(p.vocabulary).toBe("categorical-greyscale");
  });

  it("exactly CATEGORICAL_MAX_CARDINALITY distinct → still greyscale (boundary)", () => {
    const p = classify("ct", distinctStrings("ct", CATEGORICAL_MAX_CARDINALITY));
    expect(p.vocabulary).toBe("categorical-greyscale");
  });

  it(">30 distinct non-numeric → string (free-text, not plottable)", () => {
    const p = classify("ct", distinctStrings("ct", CATEGORICAL_MAX_CARDINALITY + 1));
    expect(p.vocabulary).toBe("string");
  });
});

// ----- numeric vocabulary tiers ----------------------------------------------

describe("classify — numeric tiers", () => {
  it("≤30 distinct numbers → discrete-numeric", () => {
    const p = classify("n", rowsOf("n", [1, 2, 3, 1, 2]));
    expect(p.vocabulary).toBe("discrete-numeric");
    expect(p.isNumeric).toBe(true);
  });

  it(">30 distinct numbers → continuous-numeric", () => {
    const p = classify("n", distinctNumbers("n", 50));
    expect(p.vocabulary).toBe("continuous-numeric");
    expect(p.isNumeric).toBe(true);
  });

  it("stringly-typed numbers stay categorical (typeof gate, not coercion)", () => {
    // "1"/"2"/"3" are strings → non-numeric → categorical, NOT discrete-numeric.
    const p = classify("n", rowsOf("n", ["1", "2", "3"]));
    expect(p.isNumeric).toBe(false);
    expect(p.vocabulary).toBe("categorical-palette");
  });

  it("mixed number/string column is not numeric", () => {
    const p = classify("mixed", rowsOf("mixed", [1, "a", 2]));
    expect(p.isNumeric).toBe(false);
  });
});

// ----- id-shaped override ----------------------------------------------------

describe("classify — id-shaped columns are opaque", () => {
  it.each(["id", "pt_root_id", "cell_id", "tbl.pt_root_id", "soma.id"])(
    "%s → string + isIdShaped, never plotted",
    (col) => {
      // numeric values would otherwise read as discrete-numeric; id wins.
      const p = classify(col, rowsOf(col, [1, 2, 3]));
      expect(p.isIdShaped).toBe(true);
      expect(p.vocabulary).toBe("string");
      expect(p.suitableFor).toEqual({
        x: false,
        y: false,
        hue: false,
        size: false,
        weight: false,
      });
    },
  );

  it("cell_type is NOT id-shaped (no _id suffix, no bare 'id')", () => {
    expect(classify("cell_type", rowsOf("cell_type", ["a"])).isIdShaped).toBe(false);
  });
});

// ----- hand-pinned categories ------------------------------------------------

describe("classify — hand-pinned categories", () => {
  it("cell_type with >10 distinct stays palette (undercount guard)", () => {
    // 15 distinct would normally tier to greyscale; the hand-pin keeps it
    // palette-colored for datastacks whose sample undercounts cardinality.
    const p = classify("cell_type", distinctStrings("cell_type", 15));
    expect(p.vocabulary).toBe("categorical-palette");
  });

  it("hand-pin matches on the bare name through a table prefix", () => {
    const p = classify("neurons.cell_type", distinctStrings("neurons.cell_type", 15));
    expect(p.vocabulary).toBe("categorical-palette");
  });
});

// ----- nulls + empty ---------------------------------------------------------

describe("classify — nulls and no data", () => {
  it("nulls are skipped, not counted as a distinct value", () => {
    const p = classify("ct", rowsOf("ct", ["a", null, "b", undefined, "a"]));
    expect(p.cardinality).toBe(2);
    expect(p.vocabulary).toBe("categorical-palette");
  });

  it("all-null / empty column → string (opaque)", () => {
    expect(classify("ct", rowsOf("ct", [null, null])).vocabulary).toBe("string");
    expect(classify("ct", []).vocabulary).toBe("string");
  });
});

// ----- suitableFor channel flags ---------------------------------------------

describe("classify — suitableFor flags drive picker enable state", () => {
  it("categorical → x/y/hue yes, size/weight no", () => {
    const p = classify("ct", rowsOf("ct", ["a", "b", "c"]));
    expect(p.suitableFor).toEqual({
      x: true,
      y: true,
      hue: true,
      size: false, // size/weight are numeric-only
      weight: false,
    });
  });

  it("numeric → every channel including size/weight", () => {
    const p = classify("n", rowsOf("n", [1, 2, 3]));
    expect(p.suitableFor).toEqual({
      x: true,
      y: true,
      hue: true,
      size: true,
      weight: true,
    });
  });

  it("string (>30 non-numeric) → no channel is suitable", () => {
    const p = classify("ct", distinctStrings("ct", 40));
    expect(Object.values(p.suitableFor).every((v) => v === false)).toBe(true);
  });
});

// ----- profileToFilterKind (table filter widgets) ----------------------------

describe("profileToFilterKind", () => {
  it("id-shaped → string (range filter on opaque ids is useless)", () => {
    expect(profileToFilterKind(classify("pt_root_id", rowsOf("pt_root_id", [1, 2])))).toBe(
      "string",
    );
  });

  it("numeric → number (range filter)", () => {
    expect(profileToFilterKind(classify("n", rowsOf("n", [1, 2, 3])))).toBe("number");
  });

  it("categorical (palette or greyscale) → category dropdown", () => {
    expect(profileToFilterKind(classify("ct", rowsOf("ct", ["a", "b"])))).toBe("category");
    expect(
      profileToFilterKind(classify("ct", distinctStrings("ct", 20))),
    ).toBe("category");
  });

  it("free-text string → string search", () => {
    expect(profileToFilterKind(classify("ct", distinctStrings("ct", 40)))).toBe("string");
  });
});

// ----- vizColumns shim (legacy AnalyticsRail bar/histogram chooser) ----------

describe("classifyColumn (vizColumns shim over the unified classifier)", () => {
  it("continuous-numeric → histogram", () => {
    expect(classifyColumn(distinctNumbers("n", 50), "n")).toBe("histogram");
  });

  it("discrete-numeric → bar", () => {
    expect(classifyColumn(rowsOf("n", [1, 2, 3]), "n")).toBe("bar");
  });

  it("categorical (either tier) → bar", () => {
    expect(classifyColumn(rowsOf("ct", ["a", "b"]), "ct")).toBe("bar");
    expect(classifyColumn(distinctStrings("ct", 20), "ct")).toBe("bar");
  });

  it("id-shaped and free-text string → exclude", () => {
    expect(classifyColumn(rowsOf("pt_root_id", [1, 2]), "pt_root_id")).toBe("exclude");
    expect(classifyColumn(distinctStrings("ct", 40), "ct")).toBe("exclude");
  });
});
