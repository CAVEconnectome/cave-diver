// Decoration-table eligibility, shared by every decoration picker and the
// error surfaces that explain a refused attach.
//
// The backend owns the rule (per-datastack `decoration_disallow` plus the
// datastack's synapse table — tables too large to fetch whole) and reports
// it two ways: `decoratable: false` on `/datastacks/<ds>/tables` entries,
// and a 422 `decoration_table_not_allowed` when a stale URL or recipe still
// names one. Both are read here so components don't re-derive either.

import type { ApiCallError } from "./client";
import type { TableListItem } from "./types";

export const DECORATION_NOT_ALLOWED = "decoration_table_not_allowed";

/** Whether a table may be offered in a decoration picker. A missing flag
 *  (an older cached response) counts as decoratable — the server still
 *  refuses a disallowed attach, so this is a convenience, not the gate. */
export function isDecoratable(item: Pick<TableListItem, "decoratable">): boolean {
  return item.decoratable !== false;
}

/** The refused table names when `err` is a `decoration_table_not_allowed`
 *  422, else null. An empty array means the code matched but the body
 *  named no tables. */
export function decorationNotAllowedTables(err: unknown): string[] | null {
  const body = (err as ApiCallError | null | undefined)?.body;
  if (!body || body.code !== DECORATION_NOT_ALLOWED) return null;
  const raw = body.details?.tables;
  return Array.isArray(raw)
    ? raw.filter((t): t is string => typeof t === "string")
    : [];
}
