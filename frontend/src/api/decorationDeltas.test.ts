import { describe, expect, it } from "vitest";

import { mergeRowDeltas } from "./queries";

type Row = Record<string, unknown>;

describe("mergeRowDeltas", () => {
  it("applies a delta to the row with the matching key", () => {
    const rows: Row[] = [
      { root_id: "864691128455000001", "tbl.cell_type": "5P" },
      { root_id: "864691128455000002", "tbl.cell_type": "23P" },
    ];
    const out = mergeRowDeltas(rows, { "864691128455000002": { "tbl.cell_type": "BC" } }, "root_id")!;
    expect(out[0]["tbl.cell_type"]).toBe("5P");
    expect(out[1]["tbl.cell_type"]).toBe("BC");
  });

  it("applies one delta to EVERY row sharing that key", () => {
    // The case connectivity never exercises: a synapse table has many rows
    // per root_id, so index-assignment would update only the first.
    const rows: Row[] = [
      { pre_pt_root_id: "100", id: 1, "prf.status": null },
      { pre_pt_root_id: "100", id: 2, "prf.status": null },
      { pre_pt_root_id: "200", id: 3, "prf.status": null },
    ];
    const out = mergeRowDeltas(rows, { "100": { "prf.status": "clean" } }, "pre_pt_root_id")!;
    expect(out.map((r) => r["prf.status"])).toEqual(["clean", "clean", null]);
    // Non-key fields survive the spread.
    expect(out.map((r) => r.id)).toEqual([1, 2, 3]);
  });

  it("keys on the requested column, not always root_id", () => {
    const rows: Row[] = [{ post_pt_root_id: "7", root_id: "999" }];
    const out = mergeRowDeltas(rows, { "7": { flag: true } }, "post_pt_root_id")!;
    expect(out[0].flag).toBe(true);
    // A root_id-keyed merge on the same rows must NOT match.
    expect(mergeRowDeltas(rows, { "7": { flag: true } }, "root_id")![0].flag).toBeUndefined();
  });

  it("skips rows whose key is null, undefined or empty", () => {
    const rows: Row[] = [
      { root_id: null },
      { root_id: undefined },
      { root_id: "" },
      { root_id: "5" },
    ];
    // A delta under the stringified-null key must never be picked up.
    const deltas = { null: { x: 1 }, undefined: { x: 2 }, "": { x: 3 }, "5": { x: 4 } };
    const out = mergeRowDeltas(rows, deltas, "root_id")!;
    expect(out.map((r) => r.x)).toEqual([undefined, undefined, undefined, 4]);
  });

  it("coerces a numeric key column to string for lookup", () => {
    const rows: Row[] = [{ id: 42 }];
    expect(mergeRowDeltas(rows, { "42": { hit: true } }, "id")![0].hit).toBe(true);
  });

  it("preserves untouched rows by identity", () => {
    // Identity preservation is what lets TanStack skip re-rendering rows
    // that did not change.
    const untouched: Row = { root_id: "1" };
    const changed: Row = { root_id: "2" };
    const out = mergeRowDeltas([untouched, changed], { "2": { v: 1 } }, "root_id")!;
    expect(out[0]).toBe(untouched);
    expect(out[1]).not.toBe(changed);
  });

  it("passes undefined through (an absent partner direction)", () => {
    expect(mergeRowDeltas(undefined, { "1": { v: 1 } }, "root_id")).toBeUndefined();
  });

  it("does not mutate the input rows", () => {
    const rows: Row[] = [{ root_id: "1", v: "old" }];
    mergeRowDeltas(rows, { "1": { v: "new" } }, "root_id");
    expect(rows[0].v).toBe("old");
  });
});

// --- Structural guards on the poll hook ------------------------------------
//
// The SWR poll carries two invariants that no unit test naturally covers,
// both called out in CLAUDE.md's caching section. They're cheap to assert
// against the real source, in the same spirit as the backend's
// `tests/test_revalidation_closure_binding.py`.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

function pollHookSource(): string {
  const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "queries.ts"), "utf8");
  const start = src.indexOf("function useDecorationRevalidationPoll");
  expect(start).toBeGreaterThan(-1);
  // End at the effect's dependency array, which closes the hook body —
  // slicing to the next top-level declaration would drag in the following
  // function's doc comment and make the assertions below vacuous.
  const depsAt = src.indexOf("}, [ticketId", start);
  expect(depsAt).toBeGreaterThan(start);
  const end = src.indexOf("]);", depsAt) + "]);".length;
  const body = src.slice(start, end);
  // Guard the guard: a mis-sliced body would silently pass every `not`.
  expect(body.split("\n").length).toBeGreaterThan(40);
  return body;
}

/** The effect's dependency array, exactly. */
function pollHookDeps(): string {
  const body = pollHookSource();
  const m = /\}, \[([^\]]*)\]\);\s*$/.exec(body);
  expect(m, "could not locate the effect dependency array").not.toBeNull();
  return m![1];
}

describe("useDecorationRevalidationPoll invariants", () => {
  it("never invalidates the query", () => {
    // Invalidating on a non-`ready` terminal state refetches, gets handed
    // another stale-and-ticketed response, and polls again — an
    // amplification loop that grows with open tab count. Giving up must
    // only ever `setQueryData`.
    const body = pollHookSource();
    expect(body).toContain("setQueryData");
    expect(body).not.toContain("invalidateQueries");
    expect(body).not.toContain("refetch");
  });

  it("reads the query key and merge fn from refs, not from deps", () => {
    // Both are rebuilt fresh on every render of the calling hook. Putting
    // either in the effect's dep array tears down and reschedules the
    // timer every render, so a poll whose delay outlasts the render
    // cadence would never fire.
    const body = pollHookSource();
    expect(body).toContain("queryKeyRef.current");
    expect(body).toContain("applyRef.current");
    const deps = pollHookDeps()
      .split(",")
      .map((d) => d.trim())
      .filter(Boolean);
    expect(deps).toContain("ticketId");
    expect(deps).not.toContain("queryKey");
    expect(deps).not.toContain("applyDeltas");
  });

  it("caps its attempts on the backoff schedule length", () => {
    const body = pollHookSource();
    expect(body).toContain("POLL_BACKOFF_SECONDS.length");
    expect(body).toContain("giveUp()");
  });
});
