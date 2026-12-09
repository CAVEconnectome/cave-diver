"""Validation for a caller-supplied set of decoration table names.

Shared by every surface that lets the user attach annotation tables to a
working set: `/connectivity` (JSON body `decoration_tables`), the table
browser's `/rows` (`?dec=`), and the plot / embeddings paths.

Two responsibilities:

- **Shape + size**, via :func:`validate_decoration_tables` — a name has to
  look like a CAVE table name and the list has to be bounded, because each
  entry becomes one CAVE round-trip on a cold cache.
- **Membership**, via :func:`reject_unknown_decoration_tables` — the
  per-datastack YAML has *no* allowlist of decoration tables (any CAVE
  table can be attached, and nothing in the config declares which are
  permitted), so the authority is CAVE's own table+view list as already
  fetched and cached by `/datastacks/<ds>/tables`.

Membership is deliberately **cache-only**: on a cold cache we skip the
check rather than pay an extra CAVE round-trip inside every request. An
unknown name then fails where it always did — at the decoration query
itself.

Raising `ApiError` from a service module is the established pattern here
(see `services/embeddings/cells.py`); it keeps the endpoint shells thin.
"""

import re

from cachetools.keys import hashkey

from ..errors import ApiError
from .cache_accessors import get_table_meta_cache
from .keys import is_live

# Each named decoration table costs one CAVE round-trip on a cold cache.
# The SPA offers a handful; 16 is generous headroom for a saved recipe.
# Mirrored by `_FIELD_LIMITS["decoration_tables"]` in services/recipes.py —
# a recipe you can save but not apply is worse than a rejected save.
MAX_DECORATION_TABLES = 16

# CAVE table / view names. Deliberately narrow — the value is
# interpolated into upstream query calls.
TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def validate_decoration_tables(ds: str, mat_version, raw) -> list[str]:
    """Shape-check, dedupe (order-preserving), and membership-check `raw`.

    Returns the cleaned list. Raises `ApiError(422)` for a non-list, an
    over-long list, a malformed name, or (when the table list is cached) an
    unknown name.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(
            422, "invalid_decoration_tables", "decoration_tables must be a list"
        )
    if len(raw) > MAX_DECORATION_TABLES:
        raise ApiError(
            422,
            "invalid_decoration_tables",
            f"At most {MAX_DECORATION_TABLES} decoration tables per request; "
            f"got {len(raw)}.",
        )
    tables: list[str] = []
    for name in raw:
        if not isinstance(name, str) or not TABLE_NAME_RE.match(name):
            raise ApiError(
                422,
                "invalid_decoration_tables",
                f"decoration table name is not a valid CAVE table name: {name!r}",
            )
        if name not in tables:
            tables.append(name)
    reject_unknown_decoration_tables(ds, mat_version, tables)
    return tables


def reject_unknown_decoration_tables(ds: str, mat_version, tables: list[str]) -> None:
    """Membership-check against the datastack's real table/view list.

    See the module docstring for why this is cache-only.
    """
    if not tables:
        return
    known = cached_table_names(ds, mat_version)
    if known is None:
        return
    unknown = [t for t in tables if t not in known]
    if unknown:
        raise ApiError(
            422,
            "unknown_decoration_table",
            f"unknown decoration table(s) for datastack {ds!r}: "
            f"{', '.join(sorted(unknown))}",
            hint="Pick from the tables listed by /datastacks/<ds>/tables.",
            details={"unknown_tables": sorted(unknown)},
        )


def cached_table_entries(ds: str, mat_version) -> list[dict] | None:
    """Cached table+view metadata items for `(ds, mat_version)`, or None.

    Returns the full item dicts rather than just names so callers can read
    `kind` (`"table"` vs `"view"`) — the distinction matters because views
    have no `live_query` and so cannot be fetched in live mode.
    """
    try:
        live_mode = is_live(mat_version)
        cache_key = hashkey(
            "tables_and_views", ds, "live" if live_mode else int(mat_version)
        )
        hit = get_table_meta_cache().get(cache_key)
    except Exception:
        return None
    if hit is None:
        return None
    items = (hit[0] or {}).get("tables") or []
    return [item for item in items if isinstance(item, dict) and item.get("name")]


def cached_table_names(ds: str, mat_version) -> set[str] | None:
    """Table + view names for `(ds, mat_version)`, or None if not cached."""
    entries = cached_table_entries(ds, mat_version)
    if entries is None:
        return None
    return {item["name"] for item in entries}


def is_cached_view(ds: str, mat_version, table: str) -> bool | None:
    """Whether `table` is a view, per the cached listing. None when unknown.

    None is "we can't tell from cache" — not "it's a table" — so callers
    must decide whether to probe (`services/tables.py::is_view_name`) or
    proceed. Views are omitted from the live-mode listing entirely, so a
    live-mode lookup for a real view also returns None.
    """
    entries = cached_table_entries(ds, mat_version)
    if entries is None:
        return None
    for item in entries:
        if item["name"] == table:
            return item.get("kind") == "view"
    return None
