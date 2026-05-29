/**
 * Chip ↔ dispatch sync. `predictChartKind` is the frontend mirror of the
 * backend's `resolve_plot` dispatch table; the dynamic-plot chip shows its
 * result so the user reads "scatter" / "bar" / "stripplot" / "histogram"
 * before the fetch returns.
 *
 * These cases are the one-to-one twin of `tests/test_plots_dispatch.py`. If
 * the backend dispatch changes, one of the two suites breaks — which is the
 * point: the chip must never promise a kind the backend won't render.
 *
 * The function takes pre-resolved `xIsNumeric` / `yIsNumeric` (the SPA
 * derives them from the column profile, the backend from the dataframe
 * dtype), so these tests pass the dtype intent directly rather than
 * round-tripping through `classify`.
 */
import { describe, it, expect } from "vitest";

import { predictChartKind } from "./DynamicPlotPanel";
import type { PlotBindings } from "../plots/urlState";

function kind(
  bindings: PlotBindings,
  xIsNumeric: boolean,
  yIsNumeric: boolean,
): string | null {
  return predictChartKind(bindings, xIsNumeric, yIsNumeric);
}

// ----- single-axis dispatch (twins test_plots_dispatch.py) -------------------

describe("predictChartKind — single axis", () => {
  it("x-only numeric → histogram", () => {
    expect(kind({ x: "net_size" }, true, false)).toBe("histogram");
  });

  it("x-only categorical → bar", () => {
    expect(kind({ x: "cell_type" }, false, false)).toBe("bar");
  });

  it("y-only numeric → histogram", () => {
    expect(kind({ y: "net_size" }, false, true)).toBe("histogram");
  });

  it("y-only categorical → bar (drawn horizontally by the backend)", () => {
    // Regression twin of test_y_only_categorical_is_horizontal_bar: y-only
    // used to be hardcoded histogram, losing stable ordering + true-zero
    // buckets. The chip must say "bar" to match.
    expect(kind({ y: "cell_type" }, false, false)).toBe("bar");
  });

  it("x-only numeric + weight → bar (weight forces aggregation)", () => {
    expect(kind({ x: "net_size", weight: "n_syn" }, true, false)).toBe("bar");
  });

  it("y-only numeric + weight → bar", () => {
    expect(kind({ y: "net_size", weight: "n_syn" }, false, true)).toBe("bar");
  });
});

// ----- two-axis dispatch -----------------------------------------------------

describe("predictChartKind — two axes", () => {
  it("both numeric → scatter", () => {
    expect(kind({ x: "net_size", y: "n_syn" }, true, true)).toBe("scatter");
  });

  it("categorical x + numeric y → stripplot", () => {
    expect(kind({ x: "cell_type", y: "net_size" }, false, true)).toBe("stripplot");
  });

  it("numeric x + categorical y → stripplot (horizontal, drawn by the backend)", () => {
    // Mirrors the backend: stripplot fires whenever exactly one axis is
    // numeric. numeric-x/categorical-y is the horizontal orientation.
    expect(kind({ x: "net_size", y: "cell_type" }, true, false)).toBe("stripplot");
  });

  it("both categorical → heatmap (count / weight-sum crosstab)", () => {
    expect(kind({ x: "cell_type", y: "region" }, false, false)).toBe("heatmap");
  });

  it("weight is ignored when both axes are bound", () => {
    // The explicit-both-axes builder takes the dataframe verbatim; weight is
    // a no-op there, so it must not flip the predicted kind.
    expect(kind({ x: "net_size", y: "n_syn", weight: "w" }, true, true)).toBe("scatter");
  });
});

// ----- no-axis ---------------------------------------------------------------

describe("predictChartKind — nothing bound", () => {
  it("no axis → null (the chip renders an empty/placeholder state)", () => {
    expect(kind({}, false, false)).toBeNull();
    expect(kind({ hue: "cell_type", size: "n_syn" }, false, false)).toBeNull();
  });
});
