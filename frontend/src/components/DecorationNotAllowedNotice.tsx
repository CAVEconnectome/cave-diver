import { Link } from "react-router-dom";

/**
 * Explains a `decoration_table_not_allowed` 422 — a stale URL or recipe
 * attached a table the datastack disallows as a decoration (too large to
 * fetch whole). Recoverable rather than a failure, so it uses the same
 * `notice` treatment as the table browser's join-column prompt, and links
 * each table to the table browser, where it can still be opened.
 */
export function DecorationNotAllowedNotice({
  tables,
  ds,
  mv,
}: {
  tables: string[];
  ds: string | null;
  mv: string | null;
}) {
  const carry = new URLSearchParams();
  if (ds) carry.set("ds", ds);
  if (mv) carry.set("mv", mv);
  const qs = carry.toString() ? `?${carry.toString()}` : "";
  const names = tables.length > 0 ? tables : ["A requested table"];
  return (
    <p className="notice">
      {names.map((t, i) => (
        <span key={t}>
          {i > 0 ? ", " : ""}
          {tables.length > 0 ? (
            <Link to={`/tables/${encodeURIComponent(t)}${qs}`}>{t}</Link>
          ) : (
            t
          )}
        </span>
      ))}{" "}
      {names.length === 1 ? "is" : "are"} too large to attach as a decoration
      on this datastack. Remove {names.length === 1 ? "it" : "them"} from the
      decorations; {names.length === 1 ? "it" : "they"} can still be opened in
      the table browser.
    </p>
  );
}
