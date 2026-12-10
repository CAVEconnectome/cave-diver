"""Validation for a caller-supplied set of decoration table names.

Shared by every surface that lets the user attach annotation tables to a
working set: `/connectivity` (JSON body `decoration_tables`), the table
browser's `/rows` (`?dec=`), and the plot / embeddings paths.

Three responsibilities:

- **Shape + size**, via :func:`validate_decoration_tables` — a name has to
  look like a CAVE table name and the list has to be bounded, because each
  entry becomes one CAVE round-trip on a cold cache.
- **Membership**, via :func:`reject_unknown_decoration_tables` — the
  per-datastack YAML has *no* allowlist of decoration tables (any CAVE
  table can be attached, and nothing in the config declares which are
  permitted), so the authority is CAVE's own table+view list as already
  fetched and cached by `/datastacks/<ds>/tables`.
- **Disallow list**, via :func:`reject_disallowed_decoration_tables` —
  tables too large to fetch whole (a synapse table, a per-synapse
  prediction table, a synapse-joined view). The set is the per-datastack
  YAML's ``decoration_disallow`` plus the datastack's own synapse table,
  which is always disallowed without being listed.

Membership is deliberately **cache-only**: on a cold cache we skip the
check rather than pay an extra CAVE round-trip inside every request. An
unknown name then fails where it always did — at the decoration query
itself.

The disallow check is cache-only in the same sense for its *implicit*
entry: the synapse table name comes from CAVE's datastack info as
already cached by ``cached_datastack_info``. The configured list needs
no CAVE at all. Because the request-boundary check can run before that
cache is warm (a pod's first request for a datastack), the same check is
repeated at the three whole-table readers in ``services/decoration.py``
and ``services/embeddings/decoration_join.py``, which *do* warm the info
cache on a miss — they are about to pull whole tables from CAVE, so one
cached info round-trip is noise there. That second layer also
covers tables that are attached implicitly (a ``?cells=`` predicate or a
scatter channel naming ``<table>.<col>``), which never pass through the
request-boundary list.

Raising `ApiError` from a service module is the established pattern here
(see `services/embeddings/cells.py`); it keeps the endpoint shells thin.
"""

import re

from cachetools.keys import hashkey
from flask import current_app

from ..errors import ApiError
from .cache_accessors import get_table_meta_cache
from .datastack_config import load_datastack_config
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
    reject_disallowed_decoration_tables(ds, tables)
    reject_unknown_decoration_tables(ds, mat_version, tables)
    return tables


def cached_synapse_table(ds: str) -> str | None:
    """The datastack's synapse table per the cached CAVE info, or None.

    Cache-only: reads the ``dcv_datastack_info_cache`` entry that
    ``cached_datastack_info`` fills (24h TTL) and never calls CAVE. None
    when the entry is cold, cached as a failure, or names no table.
    """
    try:
        cache = current_app.extensions.get("dcv_datastack_info_cache")
    except RuntimeError:
        return None
    if cache is None:
        return None
    hit = cache.get(ds)
    if hit is None:
        return None
    info = hit[0]
    if not isinstance(info, dict):
        return None
    name = info.get("synapse_table")
    return name if isinstance(name, str) and name else None


def _synapse_table_warming(ds: str, client_factory) -> str | None:
    """:func:`cached_synapse_table`, warming the info cache on a miss.

    Only the whole-table readers pass a `client_factory`: they are about
    to fetch entire tables from CAVE anyway, so one info round-trip (at
    most once per datastack per info-cache TTL — failures are cached
    too) is negligible next to what it can prevent. The request-boundary
    check passes none and stays cache-only.
    """
    name = cached_synapse_table(ds)
    if name is not None or client_factory is None:
        return name
    # Local import: datastack_config imports this module's regex lazily.
    from .datastack_config import cached_datastack_info

    try:
        info = cached_datastack_info(ds, client_factory())
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    name = info.get("synapse_table")
    return name if isinstance(name, str) and name else None


def disallowed_decoration_tables(ds: str, *, client_factory=None) -> set[str]:
    """Names that may not be attached as decorations on `ds`.

    The YAML ``decoration_disallow`` list plus the datastack's synapse
    table when the info cache knows it (see :func:`cached_synapse_table`;
    with a `client_factory`, a cold info cache is warmed first).
    """
    out = set(load_datastack_config(ds).decoration_disallow)
    synapse_table = _synapse_table_warming(ds, client_factory)
    if synapse_table:
        out.add(synapse_table)
    return out


def reject_disallowed_decoration_tables(
    ds: str, tables, *, client_factory=None
) -> None:
    """Raise ``ApiError(422, "decoration_table_not_allowed")`` if any of
    `tables` is on the datastack's disallow list. Order-preserving,
    deduplicated ``details["tables"]``.

    `client_factory` is for the whole-table readers only (see
    :func:`_synapse_table_warming`); request validation omits it.
    """
    names = [t for t in (tables or []) if isinstance(t, str) and t]
    if not names:
        return
    disallowed = disallowed_decoration_tables(ds, client_factory=client_factory)
    if not disallowed:
        return
    hits = list(dict.fromkeys(t for t in names if t in disallowed))
    if hits:
        raise ApiError(
            422,
            "decoration_table_not_allowed",
            f"{', '.join(hits)}: too large to attach as a decoration on "
            f"datastack {ds!r}. It can still be opened in the table browser.",
            hint=(
                "Remove the table from the decorations (or from any "
                "filter that references it); browse it under Tables instead."
            ),
            details={"tables": hits},
        )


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
