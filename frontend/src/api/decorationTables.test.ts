import { describe, expect, it } from "vitest";

import { ApiCallError } from "./client";
import {
  DECORATION_NOT_ALLOWED,
  decorationNotAllowedTables,
  isDecoratable,
} from "./decorationTables";

describe("isDecoratable", () => {
  it("is false only for an explicit false", () => {
    expect(isDecoratable({ decoratable: false })).toBe(false);
    expect(isDecoratable({ decoratable: true })).toBe(true);
    expect(isDecoratable({})).toBe(true);
  });
});

describe("decorationNotAllowedTables", () => {
  it("returns the refused tables for the disallow code", () => {
    const err = new ApiCallError(422, {
      code: DECORATION_NOT_ALLOWED,
      message: "synapses_v1dd: too large to attach as a decoration",
      details: { tables: ["synapses_v1dd", 7] },
    });
    expect(decorationNotAllowedTables(err)).toEqual(["synapses_v1dd"]);
  });

  it("is null for any other failure", () => {
    expect(
      decorationNotAllowedTables(
        new ApiCallError(422, { code: "unknown_decoration_table", message: "x" }),
      ),
    ).toBeNull();
    expect(decorationNotAllowedTables(new ApiCallError(502, null))).toBeNull();
    expect(decorationNotAllowedTables(new Error("boom"))).toBeNull();
    expect(decorationNotAllowedTables(null)).toBeNull();
  });
});
