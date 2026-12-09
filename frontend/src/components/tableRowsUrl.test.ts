import { describe, expect, it } from "vitest";

import { DEFAULT_COLLAPSED_BUCKETS } from "./columnOrder";
import type { ColumnKind } from "./tableColumns";
import {
  COLLAPSED_NONE_SENTINEL,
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

const sp = (q: string) => new URLSearchParams(q);

describe("readFilterParamsForApi", () => {
  it("strips the f_ prefix and ignores everything else", () => {
    const out = readFilterParamsForApi(sp("ds=minnie&f_cell_type=5P&f_n__gte=3&limit=200000&sort=id:asc"));
    expect(out).toEqual({ cell_type: "5P", n__gte: "3" });
  });

  it("ignores a bare prefix with no column name", () => {
    expect(readFilterParamsForApi(sp("f_=x"))).toEqual({});
  });

  it("does not pick up the merged-column filter param", () => {
    // Merged filters use the clause grammar in `?dec_filter=` and are
    // applied post-merge on the server; they must never be forwarded as a
    // base-table (SQL-side) filter.
    expect(readFilterParamsForApi(sp("dec_filter=prf.status:eq:t"))).toEqual({});
  });
});

describe("filterSignature", () => {
  it("is insensitive to URL key order", () => {
    expect(filterSignature(sp("f_b=2&f_a=1"))).toBe(filterSignature(sp("f_a=1&f_b=2")));
  });

  it("ignores non-filter params", () => {
    // Changing the datastack or the sort must not re-trigger filter
    // hydration and stomp the user's in-progress draft.
    expect(filterSignature(sp("f_a=1&ds=x&sort=id:asc"))).toBe(filterSignature(sp("f_a=1&ds=y")));
  });

  it("changes when a filter value changes", () => {
    expect(filterSignature(sp("f_a=1"))).not.toBe(filterSignature(sp("f_a=2")));
  });

  it("distinguishes absent from empty", () => {
    expect(filterSignature(sp("ds=x"))).toBe("");
  });
});

describe("hasFilterParams", () => {
  it("detects the filter family only", () => {
    expect(hasFilterParams(sp("ds=x&f_a=1"))).toBe(true);
    expect(hasFilterParams(sp("ds=x&sort=a:asc&dec=t"))).toBe(false);
  });
});

describe("sort codec", () => {
  it("round-trips multi-column sort", () => {
    const sorting = [
      { id: "num_syn", desc: true },
      { id: "cell_type", desc: false },
    ];
    const encoded = encodeSort(sorting)!;
    expect(encoded).toBe("num_syn:desc,cell_type:asc");
    expect(parseSort(encoded)).toEqual(sorting);
  });

  it("round-trips a dotted merged column without escaping", () => {
    // Commas and colons can't occur in CAVE column names, so `<table>.<col>`
    // needs no encoding.
    const sorting = [{ id: "proofreading_status_and_strategy.status_axon", desc: true }];
    expect(parseSort(encodeSort(sorting)!)).toEqual(sorting);
  });

  it("encodes empty sort as null so the key is dropped", () => {
    expect(encodeSort([])).toBeNull();
  });

  it("parses absent as empty", () => {
    expect(parseSort(null)).toEqual([]);
    expect(parseSort("")).toEqual([]);
  });

  it("defaults a missing or garbage direction to ascending", () => {
    expect(parseSort("a")).toEqual([{ id: "a", desc: false }]);
    expect(parseSort("a:sideways")).toEqual([{ id: "a", desc: false }]);
  });

  it("drops duplicate columns, keeping the first", () => {
    expect(parseSort("a:desc,a:asc")).toEqual([{ id: "a", desc: true }]);
  });

  it("filters to known columns only when a list is supplied", () => {
    expect(parseSort("a:asc,gone:desc", ["a"])).toEqual([{ id: "a", desc: false }]);
    // Without a list, an unknown id survives — a shared link's sort must
    // not be dropped before the first response lands.
    expect(parseSort("a:asc,gone:desc")).toHaveLength(2);
  });
});

describe("collapsed codec", () => {
  it("treats an absent param as the defaults", () => {
    // Not "nothing collapsed" — every fresh URL should still collapse the
    // bookkeeping group.
    expect(parseCollapsed(null, DEFAULT_COLLAPSED_BUCKETS)).toEqual(
      new Set(DEFAULT_COLLAPSED_BUCKETS),
    );
    expect(parseCollapsed(null, DEFAULT_COLLAPSED_BUCKETS).has("demoted")).toBe(true);
  });

  it("round-trips an explicit set", () => {
    const set = new Set(["demoted", "proofreading_status_and_strategy"]);
    expect(parseCollapsed(encodeCollapsed(set), DEFAULT_COLLAPSED_BUCKETS)).toEqual(set);
  });

  it("round-trips 'the user expanded everything' via the sentinel", () => {
    // The whole reason the sentinel exists: an empty string would be
    // indistinguishable from absent, which means defaults.
    const encoded = encodeCollapsed(new Set());
    expect(encoded).toBe(COLLAPSED_NONE_SENTINEL);
    expect(parseCollapsed(encoded, DEFAULT_COLLAPSED_BUCKETS)).toEqual(new Set());
  });

  it("falls back to defaults for an empty or garbage value", () => {
    expect(parseCollapsed("", DEFAULT_COLLAPSED_BUCKETS)).toEqual(
      new Set(DEFAULT_COLLAPSED_BUCKETS),
    );
    expect(parseCollapsed(" , , ", DEFAULT_COLLAPSED_BUCKETS)).toEqual(
      new Set(DEFAULT_COLLAPSED_BUCKETS),
    );
  });

  it("an explicit value always wins over the supplied defaults", () => {
    // Defaults are a fallback for a *truly absent* param only. The legacy
    // localStorage preference is passed in as `defaults` at migration time,
    // so this is what stops it overriding a `coll` a shared link carried.
    const legacy = ["demoted", "position"];
    expect(parseCollapsed("string", legacy)).toEqual(new Set(["string"]));
    // ...including the "expand everything" sentinel.
    expect(parseCollapsed(COLLAPSED_NONE_SENTINEL, legacy)).toEqual(new Set());
    // Only an absent param falls back.
    expect(parseCollapsed(null, legacy)).toEqual(new Set(legacy));
  });

  it("sorts for a stable URL", () => {
    expect(encodeCollapsed(new Set(["z", "a"]))).toBe(encodeCollapsed(new Set(["a", "z"])));
  });
});

describe("completenessFor", () => {
  it("reports complete when the scan did not hit the cap", () => {
    const c = completenessFor({ limitHit: false, hasBaseFilter: false, rowCount: 812, limit: 20000 });
    expect(c.state).toBe("complete");
    expect(c.label).toBe("complete");
  });

  it("reports complete (filtered) when a filter narrowed below the cap", () => {
    const c = completenessFor({ limitHit: false, hasBaseFilter: true, rowCount: 12, limit: 20000 });
    expect(c.state).toBe("complete");
    expect(c.label).toBe("complete (filtered)");
    expect(c.tooltip).toContain("Every matching row");
  });

  it("reports partial with no filter as a prefix of an unknown total", () => {
    const c = completenessFor({ limitHit: true, hasBaseFilter: false, rowCount: 20000, limit: 20000 });
    expect(c.state).toBe("partial-unfiltered");
    expect(c.label).toBe("partial — 20,000 of many");
    expect(c.tooltip).toContain("larger than the 20,000-row cap");
  });

  it("reports a capped filtered scan as a lower bound, never as exact", () => {
    const c = completenessFor({ limitHit: true, hasBaseFilter: true, rowCount: 20000, limit: 20000 });
    expect(c.state).toBe("partial-filtered");
    expect(c.label).toBe("partial — 20,000 matches");
    expect(c.tooltip).toContain("at least");
    expect(c.tooltip).toContain("more may exist");
  });

  it("never labels a capped response complete", () => {
    // The dishonest-green-pill regression, in one assertion.
    for (const hasBaseFilter of [true, false]) {
      for (const postMergeFiltered of [true, false]) {
        const c = completenessFor({
          limitHit: true, hasBaseFilter, postMergeFiltered,
          rowCount: 5, limit: 20000,
        });
        expect(c.state).not.toBe("complete");
        expect(c.label).not.toContain("complete");
        expect(c.partial).toBe(true);
      }
    }
  });

  describe("post-merge filtering on a capped scan", () => {
    const capped = {
      limitHit: true,
      hasBaseFilter: false,
      postMergeFiltered: true,
      rowCount: 3,
      scannedCount: 20000,
      limit: 20000,
    };

    it("says 'of first N scanned', not 'matches'", () => {
      // The distinction that matters: with a merged predicate applied after
      // truncation, rowCount is NOT a lower bound on the total, so the
      // wording must not imply one.
      const c = completenessFor(capped);
      expect(c.state).toBe("partial-scanned");
      expect(c.label).toBe("partial — 3 of first 20,000 scanned");
      expect(c.label).not.toContain("matches");
      expect(c.tooltip).not.toContain("at least");
    });

    it("points the remedy at the base filter, not the merged one", () => {
      // Narrowing the merged predicate cannot pull rows past the cap.
      expect(completenessFor(capped).tooltip).toContain("base-table column");
    });

    it("outranks the base-filter wording when both are active", () => {
      const c = completenessFor({ ...capped, hasBaseFilter: true });
      expect(c.state).toBe("partial-scanned");
    });

    it("is complete when the scan did not hit the cap", () => {
      const c = completenessFor({ ...capped, limitHit: false });
      expect(c.state).toBe("complete");
      expect(c.label).toBe("complete (filtered)");
    });
  });

  describe("the cap the server actually applied", () => {
    // Attaching decoration tables lowers the server's row ceiling
    // (200,000 -> 50,000). The SPA computes its own `rowLimit`, so quoting
    // that in the disclosure would name a cap that never existed — in the
    // one piece of UI whose entire job is to be trustworthy.
    const clamped = {
      limitHit: true,
      hasBaseFilter: false,
      rowCount: 50000,
      scannedCount: 50000,
      limit: 50000,          // what the server applied
      requestedLimit: 200000, // what the client asked for
      hasAttachments: true,
    };

    it("quotes the applied cap, never the requested one", () => {
      const c = completenessFor(clamped);
      expect(c.tooltip).toContain("50,000-row cap");
      expect(c.tooltip).not.toContain("200,000-row cap");
    });

    it("names attachment as the reason the cap dropped", () => {
      // Otherwise a view that was complete a moment ago turns partial with
      // no visible cause, and the user concludes the data changed.
      const c = completenessFor(clamped);
      expect(c.tooltip).toContain("dropped from 200,000 to 50,000");
      expect(c.tooltip).toContain("detach");
    });

    it("says nothing about clamping when the server honored the request", () => {
      const c = completenessFor({ ...clamped, limit: 200000, requestedLimit: 200000 });
      expect(c.tooltip).not.toContain("dropped from");
    });

    it("says nothing about clamping with no attachments", () => {
      const c = completenessFor({ ...clamped, hasAttachments: false });
      expect(c.tooltip).not.toContain("dropped from");
    });

    it("discloses the clamp on the post-merge-filtered state too", () => {
      const c = completenessFor({ ...clamped, postMergeFiltered: true, rowCount: 3 });
      expect(c.state).toBe("partial-scanned");
      expect(c.tooltip).toContain("dropped from 200,000 to 50,000");
    });
  });

  describe("client-side filtering", () => {
    it("counts the rows actually on screen", () => {
      // The pill sits next to a "N of M rows" counter; reporting the full
      // loaded count while the table shows fewer puts two numbers on screen
      // that contradict each other.
      const c = completenessFor({
        limitHit: false, hasBaseFilter: false, clientFiltered: true,
        rowCount: 12, limit: 20000,
      });
      expect(c.label).toBe("complete (filtered)");
      expect(c.tooltip).toContain("12 rows");
    });

    it("cannot rescue a partial scan", () => {
      // A client filter runs over the loaded slice only, so it never makes
      // an incomplete result complete.
      const c = completenessFor({
        limitHit: true, hasBaseFilter: false, clientFiltered: true,
        rowCount: 5, limit: 20000,
      });
      expect(c.partial).toBe(true);
      expect(c.state).not.toBe("complete");
    });
  });

  describe("degraded attachments", () => {
    it("is orthogonal to partial: rows complete, a column missing", () => {
      const c = completenessFor({
        limitHit: false, hasBaseFilter: false, rowCount: 10, limit: 20000,
        decorationStatus: "degraded",
      });
      expect(c.state).toBe("complete");
      expect(c.partial).toBe(false);
      expect(c.degraded).toBe(true);
      expect(c.tooltip).toContain("could not be loaded");
    });

    it("is not set for fresh or stale attachments", () => {
      for (const decorationStatus of ["fresh", "stale"] as const) {
        const c = completenessFor({
          limitHit: false, hasBaseFilter: false, rowCount: 10, limit: 20000,
          decorationStatus,
        });
        expect(c.degraded).toBe(false);
      }
    });

    it("annotates a partial state too", () => {
      const c = completenessFor({
        limitHit: true, hasBaseFilter: false, rowCount: 10, limit: 20000,
        decorationStatus: "degraded",
      });
      expect(c.partial).toBe(true);
      expect(c.degraded).toBe(true);
    });
  });
});


describe("isBaseTableColumn", () => {
  it("accepts the base table's own columns", () => {
    for (const c of ["cell_type", "pt_root_id", "volume", "_odd", "id"]) {
      expect(isBaseTableColumn(c)).toBe(true);
    }
  });

  it("rejects merged `<table>.<col>` columns", () => {
    expect(isBaseTableColumn("proofreading_status_and_strategy.status_axon")).toBe(false);
    expect(isBaseTableColumn("aibs_metamodel_celltypes_v661.cell_type")).toBe(false);
  });
});

describe("hydrateColumnFiltersFromUrl", () => {
  const kinds: Record<string, ColumnKind> = {
    cell_type: "category",
    "prf.status_axon": "category",
  };

  it("hydrates a base-table filter", () => {
    const out = hydrateColumnFiltersFromUrl(
      sp("f_cell_type=BC"), ["cell_type"], kinds,
    );
    expect(out).toEqual([{ id: "cell_type", value: "BC" }]);
  });

  it("never hydrates a merged column from an f_ param", () => {
    // The regression this guards: a dotted name in the `f_` family is
    // forwarded to the backend as a base-table filter, where
    // `parse_filters` rejects the dot outright with 422 `invalid_filter`.
    // Merged predicates belong in `?dec_filter=`.
    const out = hydrateColumnFiltersFromUrl(
      sp("f_prf.status_axon=true"), ["prf.status_axon"], kinds,
    );
    expect(out).toEqual([]);
  });

  it("ignores columns the table no longer has", () => {
    // A shared link naming a dropped column must fail silent, not throw.
    expect(
      hydrateColumnFiltersFromUrl(sp("f_gone=1"), ["cell_type"], kinds),
    ).toEqual([]);
  });
});
