import { describe, expect, it } from "vitest";

import {
  NGL_LOADED_CAP,
  NGL_VISIBLE_CAP,
  capForNgl,
  nglScopeTooltip,
} from "./nglScope";

function ids(n: number): string[] {
  // Root-id-shaped strings past 2^53 — these must never be Number()'d.
  return Array.from({ length: n }, (_, i) => String(864691128455000000n + BigInt(i)));
}

describe("capForNgl", () => {
  it("passes a small set through untouched and renders everything", () => {
    const input = ids(5);
    const scope = capForNgl(input);
    expect(scope.loaded).toEqual(input);
    // No visible subset => the request omits visible_root_ids, which the
    // backend reads as "render everything".
    expect(scope.visible).toBeUndefined();
    expect(scope.truncated).toBe(false);
    expect(scope.total).toBe(5);
  });

  it("renders everything exactly at the visible cap", () => {
    const scope = capForNgl(ids(NGL_VISIBLE_CAP));
    expect(scope.visible).toBeUndefined();
    expect(scope.truncated).toBe(false);
  });

  it("splits visible/hidden one past the visible cap", () => {
    const scope = capForNgl(ids(NGL_VISIBLE_CAP + 1));
    expect(scope.loaded).toHaveLength(NGL_VISIBLE_CAP + 1);
    expect(scope.visible).toHaveLength(NGL_VISIBLE_CAP);
    // Everything still loads — only rendering is capped.
    expect(scope.truncated).toBe(false);
  });

  it("keeps the visible subset inside the loaded set", () => {
    const scope = capForNgl(ids(500));
    expect(scope.visible).toHaveLength(NGL_VISIBLE_CAP);
    const loaded = new Set(scope.loaded);
    for (const id of scope.visible!) expect(loaded.has(id)).toBe(true);
    // And no duplicates crept in via the reservoir swap.
    expect(new Set(scope.visible!).size).toBe(scope.visible!.length);
  });

  it("truncates past the loaded cap and reports it", () => {
    const scope = capForNgl(ids(NGL_LOADED_CAP + 250));
    expect(scope.loaded).toHaveLength(NGL_LOADED_CAP);
    expect(scope.total).toBe(NGL_LOADED_CAP + 250);
    // The disclosure the table browser's "all (N) · partial" label hangs on.
    expect(scope.truncated).toBe(true);
    expect(new Set(scope.loaded).size).toBe(NGL_LOADED_CAP);
  });

  it("stays at or under the backend's _SEGMENTS_LINK_MAX_IDS", () => {
    // A loaded set over the cap would 422 `too_many_segments` server-side.
    expect(capForNgl(ids(50_000)).loaded.length).toBeLessThanOrEqual(10_000);
  });

  it("handles an empty set without inventing a visible subset", () => {
    const scope = capForNgl([]);
    expect(scope.loaded).toEqual([]);
    expect(scope.visible).toBeUndefined();
    expect(scope.truncated).toBe(false);
  });
});

describe("nglScopeTooltip", () => {
  it("is null when nothing is capped", () => {
    expect(nglScopeTooltip(capForNgl(ids(3)))).toBeNull();
  });

  it("discloses the visible/hidden split", () => {
    const text = nglScopeTooltip(capForNgl(ids(100)))!;
    expect(text).toContain("20 render on arrival");
    expect(text).toContain("80");
    expect(text).not.toContain("subsampled");
  });

  it("discloses truncation when the loaded cap bites", () => {
    const text = nglScopeTooltip(capForNgl(ids(NGL_LOADED_CAP + 1)))!;
    expect(text).toContain("subsampled");
    expect(text).toContain("10,000");
  });
});
