import logging
import re

import pandas as pd
from flask import Blueprint, jsonify, request

from ..auth import datastack_view_required
from ._helpers import (
    bind_request_context,
    int_arg_or_422,
    make_request_client_factory,
    raise_upstream_or_502,
    request_client_or_401,
)
from ..errors import ApiError
from ..services.datastack_config import (
    cached_datastack_info,
    check_live_allowed,
    latest_valid_mat_version,
)
from ..services.cell_filters import apply_cell_filters, parse_cell_filters
from ..services.columnar_lookup import lookup_records
from ..services.decoration import mint_table_ticket, snapshot_decorations
from ..services.decoration_tables import validate_decoration_tables
from ..services.keys import is_live
from ..services.table_decoration import (
    decoration_column_groups,
    extract_join_ids,
    join_column_dtype_warning,
    merge_decoration_columns,
)
from ..services.tables import (
    AmbiguousJoinColumn,
    NoJoinColumn,
    TableQuery,
    parse_filters,
    resolve_join_column,
    validate_join_column_name,
)
from ..services.timing import timer

logger = logging.getLogger(__name__)


def _to_string_id(v):
    """Convert one cell value to a string id, preserving null. Cast through
    `int(v)` first so a numpy int64 / pandas nullable Int64 / float-with-no-
    fraction all round-trip to the canonical decimal string with no `.0`
    suffix or scientific notation."""
    if v is None or pd.isna(v):
        return None
    try:
        return str(int(v))
    except (TypeError, ValueError):
        return str(v)


# Match any column name that reads as an opaque integer id:
#   - `id`                        (table primary key)
#   - `*_id`                      (FKs, root_id, supervoxel_id, cell_id, …)
#   - `id_ref`, `*_id_ref`        (the joined-row id from a reference-table
#                                   query; same precision concerns as the
#                                   un-suffixed form, just on a joined column)
# `(?:^|_)id(?:_ref)?$` rejects `created_ref`, `valid_ref` (no `id` segment),
# but matches the four shapes above.
_ID_COLUMN_PATTERN = re.compile(r"(?:^|_)id(?:_ref)?$")


def _stringify_id_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Stringify any column whose name reads as an opaque integer id —
    `id`, `pt_root_id`, `pre_pt_supervoxel_id`, `cell_id`, `target_id`,
    `id_ref`, `*_id_ref`.

    int64 values larger than 2^53 lose precision when JavaScript parses
    them as `Number` (float64), so root_ids and supervoxel_ids regularly
    arrive at the SPA *wrong* unless we serialize them as JSON strings.
    Connectivity endpoints already do this manually for `root_id`; this
    helper extends the same rule to every id-shaped column the rows
    endpoint might serve, including ones we didn't anticipate (custom
    views, new annotation schemas).

    Frontend convention (see `plots/columns.ts::isIdShaped` and the
    CLAUDE.md note "Root IDs are strings end-to-end") matches: id-shaped
    cells are rendered as opaque copy-able strings, never `Number()`-coerced.
    """
    for col in df.columns:
        if _ID_COLUMN_PATTERN.search(col):
            df[col] = df[col].apply(_to_string_id)
    return df

# Default and ceiling for the per-table row limit. The default is large
# enough that every typical CAVE table (10–100k rows) fits in a single
# request; the ceiling matches CAVE's own backend cap, so a power user can
# `?limit=200000` if they really need it. The SPA stays at the default and
# uses server-side filters to narrow when the cap actually fires.
_DEFAULT_ROW_LIMIT = 20_000
_MAX_ROW_LIMIT = 200_000

# Lower ceiling when decoration tables are attached. Same number and the
# same reasoning as `_MAX_CELLS_LIMIT` in services/embeddings/cells.py:
# beyond this the client is the bottleneck. 200k rows widened by ~20 merged
# columns is a several-hundred-megabyte JSON body. Clamped rather than
# rejected, and echoed back in the response's `limit`, so the truncation is
# disclosed the same way the base cap is.
_MAX_ROW_LIMIT_WITH_DEC = 50_000

# Merged-column predicates per request. Matches `_MAX_AGGREGATION_RULES` on
# /connectivity: each clause is one pandas mask over the merged slice, so the
# cost is bounded, but an unbounded list is still a free amplification knob.
_MAX_DEC_FILTERS = 16

# Root ids per SWR revalidation ticket. `mint_ticket` stores one digest per
# root in a 4096-slot TTLCache and the response echoes `pending_root_ids` in
# full, so this bounds both. 5,000 is the scale that machinery was built for
# (cf. `_SEGMENTS_LINK_MAX_IDS = 10000`); a wider slice simply forgoes the
# ticket and is reported `stale` instead.
_TICKET_MAX_ROOT_IDS = 5_000


bp = Blueprint("table_rows", __name__, url_prefix="/datastacks")


@bp.route("/<ds>/tables/<table>/rows", methods=["GET"])
@datastack_view_required
def rows(ds: str, table: str):
    args = request.args.to_dict(flat=True)
    # `?offset=abc` / `?limit=-1` are caller errors, not server errors —
    # `int_arg_or_422` turns both into a 422 instead of the 500 a bare
    # `int()` used to raise. `minimum` rejects (silently bumping a
    # negative offset would serve a different page than asked for);
    # `maximum` clamps to _MAX_ROW_LIMIT, which is a service-side ceiling
    # the response echoes back in its `limit` field.
    offset = int_arg_or_422("offset", 0, minimum=0)
    limit = int_arg_or_422(
        "limit", _DEFAULT_ROW_LIMIT, minimum=1, maximum=_MAX_ROW_LIMIT
    )
    select_columns_raw = args.get("select_columns")
    select_columns = [c.strip() for c in select_columns_raw.split(",")] if select_columns_raw else None
    is_view_raw = args.get("is_view")
    is_view = is_view_raw.lower() in {"1", "true", "yes"} if is_view_raw is not None else None

    mat_version = args.get("mat_version") or None
    bind_request_context(ds, mat_version, table=table)

    # Parsed before the CAVE client is built: a malformed filter name is a
    # 422 and must not first cost an auth round-trip (same convention as
    # the request caps in `tests/test_input_caps.py`).
    filters = parse_filters(args)

    # Decoration tables to merge onto this table's rows, as `?dec=a,b`.
    # Shape/size/membership validated here — shared with `/connectivity`, so
    # both surfaces reject the same names with the same codes.
    dec_raw = args.get("dec")
    decoration_tables = validate_decoration_tables(
        ds, mat_version,
        [t.strip() for t in dec_raw.split(",") if t.strip()] if dec_raw else None,
    )

    # Explicit join column, shape-checked pre-client. Presence in the frame
    # can only be checked after the query — CAVE is the only source of a
    # view's column list — so that half happens below.
    join_column_raw = args.get("dec_join_column")
    explicit_join_column: str | None = None
    if join_column_raw:
        try:
            explicit_join_column = validate_join_column_name(join_column_raw)
        except ValueError as exc:
            raise ApiError(422, "invalid_join_column", str(exc)) from exc

    # Merged-column predicates, in the `<table>.<col>:<op>:<val>` clause
    # grammar shared with `?cells=`. Deliberately a different syntax from the
    # `?col=val` base filters above, because the two run in different engines
    # with different semantics: base filters become CAVE/SQL kwargs applied
    # *before* the row cap, these become pandas masks applied *after* the
    # merge. Making them look alike while behaving differently is exactly the
    # quiet dishonesty the completeness pill exists to prevent.
    try:
        dec_filters = parse_cell_filters(args.get("dec_filter"))
    except ValueError as exc:
        raise ApiError(422, "invalid_dec_filter", str(exc)) from exc
    if len(dec_filters) > _MAX_DEC_FILTERS:
        raise ApiError(
            422, "too_many_dec_filters",
            f"At most {_MAX_DEC_FILTERS} merged-column filters per request; "
            f"got {len(dec_filters)}.",
        )
    for clause in dec_filters:
        if clause.table == "seed":
            # `apply_cell_filters` resolves `seed.*` against the explorer's
            # connectivity-seed column space, which this endpoint has none
            # of — the clause would silently go inert rather than filter.
            raise ApiError(
                422, "invalid_dec_filter",
                "the `seed` pseudo-table has no meaning on table rows",
            )
        if clause.table not in decoration_tables:
            raise ApiError(
                422, "dec_filter_unknown_table",
                f"dec_filter references table {clause.table!r}, which is not "
                "attached",
                hint="add it to ?dec= or drop the predicate",
                details={"attached": decoration_tables},
            )
    if dec_filters and offset > 0:
        # A post-merge filter over a `[offset, offset+limit)` window is not a
        # stable pager: rows are dropped *after* the window is chosen, so
        # page N+1 does not continue where page N left off. The SPA never
        # varies offset; refusing stops a caller from building a silently
        # wrong pager. Easy to relax if real paging arrives.
        raise ApiError(
            422, "unsupported_offset_with_dec_filter",
            "offset is not supported together with dec_filter",
            hint="filter without an offset, or narrow the base-table filters "
                 "instead so the whole matching set fits in one page",
        )

    if decoration_tables:
        # Gated on `dec` only: calling this unconditionally would change
        # behavior for existing live rows requests, which is a separate fix.
        try:
            check_live_allowed(ds, mat_version)
        except ValueError as exc:
            raise ApiError(422, "live_mode_disallowed", str(exc)) from exc
        # Projecting the join key away makes every row merge to null.
        if select_columns is not None and explicit_join_column is None:
            raise ApiError(
                422, "join_column_required",
                "select_columns with dec requires an explicit dec_join_column",
                hint="pass dec_join_column so the join key is not projected away",
            )
        limit = min(limit, _MAX_ROW_LIMIT_WITH_DEC)

    client = request_client_or_401(ds, mat_version)

    # In live mode, pre-resolve the latest valid mat version and stamp it on
    # the client. Setting `client.materialize.version` is what makes
    # `get_views()` / `get_tables_metadata()` work (those need a concrete
    # materialization); it does NOT affect `.live_query()`, which uses a
    # timestamp instead of the version field, so tables in live mode still
    # query the live timestamp correctly below.
    if is_live(mat_version):
        latest = latest_valid_mat_version(client)
        if latest is None:
            raise ApiError(
                502, "no_valid_mat_versions",
                f"No valid materialization versions available for {ds!r} — "
                f"cannot resolve 'live' to a concrete row set.",
            )
        client.materialize.version = latest

    # Detect whether the target is a view. The SPA's `is_view` query param
    # wins when present; otherwise fall back to a CAVE lookup. With the
    # version stamp above, `get_views()` works even in live mode.
    detected_is_view: bool
    if is_view is not None:
        detected_is_view = is_view
    else:
        try:
            detected_is_view = table in client.materialize.get_views()
        except Exception:
            detected_is_view = False

    # mat_version dispatch: tables in live mode go through `.live_query()`
    # (live timestamp at the CAVE layer — exactly what the user asked for
    # when they picked "live"); views in live mode fall back to `.query()`
    # against the substituted latest version because CAVE doesn't support
    # live joins. Materialized requests pass through unchanged.
    mat_version_for_query: int | str | None = mat_version
    if is_live(mat_version) and detected_is_view:
        mat_version_for_query = client.materialize.version

    try:
        tq = TableQuery(
            client, table, filters=filters,
            is_view=detected_is_view,
            mat_version=mat_version_for_query,
        )
    except ValueError as exc:
        raise ApiError(422, "invalid_query", str(exc)) from exc

    # Pull positions in the datastack's viewer_resolution so a row's
    # `*_pt_position_x/y/z` triple drops straight into a Neuroglancer URL
    # without any nm conversion. Reads from the long-TTL
    # `dcv_datastack_info_cache` (24h) so warm pods skip the info-service
    # round-trip entirely. The viewer-resolution components are stable
    # properties of the datastack, so caching with the rest of
    # datastack-info is correct. Failures fall back to the table's
    # native resolution — better to serve rows in surprising units than
    # to refuse the page.
    info_dict = cached_datastack_info(ds, client) or {}
    rx = info_dict.get("viewer_resolution_x")
    ry = info_dict.get("viewer_resolution_y")
    rz = info_dict.get("viewer_resolution_z")
    if rx is not None and ry is not None and rz is not None:
        desired_resolution = [float(rx), float(ry), float(rz)]
    else:
        desired_resolution = None

    # Keep the join key in the projection even if the caller's
    # `select_columns` omitted it, otherwise every row merges to null.
    select_columns_for_query = select_columns
    if (
        decoration_tables
        and select_columns_for_query is not None
        and explicit_join_column is not None
        and explicit_join_column not in select_columns_for_query
    ):
        select_columns_for_query = [*select_columns_for_query, explicit_join_column]

    try:
        df = tq.rows(
            offset=offset, limit=limit,
            select_columns=select_columns_for_query,
            desired_resolution=desired_resolution,
        )
    except KeyError as exc:
        raise ApiError(404, "table_not_found", f"No such table or view: {table}") from exc
    except Exception as exc:
        raise ApiError(502, "cave_upstream", str(exc)) from exc

    # `scanned_count` is the size of the base (SQL-side) slice, before any
    # merge. It is what `limit_hit` is computed from, and it stays the honest
    # denominator once post-merge filtering lands in the next step.
    scanned_count = int(df.shape[0])

    # --- decoration merge -------------------------------------------------
    decorations: dict | None = None
    column_groups: list[dict] = []
    if decoration_tables:
        try:
            join_column = resolve_join_column(list(df.columns), explicit_join_column)
        except KeyError as exc:
            raise ApiError(
                422, "unknown_join_column",
                f"join column {explicit_join_column!r} is not a column of {table!r}",
                details={"columns": list(df.columns)},
            ) from exc
        except AmbiguousJoinColumn as exc:
            raise ApiError(
                422, "ambiguous_join_column", str(exc),
                hint="pass dec_join_column to pick one",
                details={"candidates": exc.candidates},
            ) from exc
        except NoJoinColumn as exc:
            raise ApiError(
                422, "no_join_column", str(exc),
                details={"columns": list(df.columns)},
            ) from exc

        # Decorations are keyed by root_id at a concrete materialization.
        #
        # Pass the mat_version through in *exactly* the form `/connectivity`
        # uses — the raw query-param string — because it lands in
        # `decoration_cache_key(ds, mat_version, table)` verbatim.
        # Normalizing to an int here would key a parallel set of entries and
        # silently break snapshot sharing between the two surfaces, which is
        # the whole reason this path reuses the decoration cache.
        #
        # In live mode reuse the version already substituted onto the client
        # rather than keying on `"live"`: that keeps entries shared with
        # materialized requests, and makes view-backed decoration tables
        # (which have no `live_query`) work at all.
        dec_mat_version = (
            client.materialize.version if is_live(mat_version) else mat_version
        )
        # Reported form is the concrete integer version. Only for the
        # response body — never for a cache key.
        try:
            dec_mat_version_reported = int(dec_mat_version)
        except (TypeError, ValueError):
            dec_mat_version_reported = dec_mat_version
        try:
            client_factory = make_request_client_factory(ds, mat_version)
        except ValueError as exc:
            raise ApiError(401, "no_auth_token", str(exc)) from exc

        try:
            with timer("decoration_snapshots"):
                snapshots = snapshot_decorations(
                    client_factory=client_factory,
                    ds=ds,
                    mat_version=dec_mat_version,
                    tables=decoration_tables,
                )
        except Exception as exc:
            raise_upstream_or_502(exc, "cave_upstream", "Failed to load decorations")

        dtype_warning = join_column_dtype_warning(df, join_column)
        if dtype_warning is not None:
            # Root ids past 2**53 are already corrupted by the time a float
            # column reaches us; this can only be surfaced, not fixed here.
            logger.warning(
                "table_rows_join_column_float",
                extra={
                    "datastack": ds, "table": table,
                    "join_column": join_column, "dtype": dtype_warning,
                },
            )

        join_ids = extract_join_ids(df, join_column)
        with timer("decoration_merge"):
            df, merge_stats = merge_decoration_columns(
                df, snapshots, join_ids, order=decoration_tables,
            )
        column_groups = decoration_column_groups(snapshots, order=decoration_tables)

        # --- honesty gate --------------------------------------------------
        #
        # Refuse to filter on a table whose snapshot could not be loaded.
        # This is the one place a degraded decoration must be an error
        # rather than a blank column: filtering `prf.status_axon:eq:t`
        # against a table that failed to load returns "no proofread cells
        # exist", which is *wrong*, not partial — and no completeness
        # disclosure can rescue a confidently empty result. An unavailable
        # table that nothing filters on is still served (as omitted
        # columns + `status: "degraded"`), because that degrades display
        # only.
        unavailable_filtered = sorted({
            clause.table
            for clause in dec_filters
            if snapshots.get(clause.table) is not None
            and snapshots[clause.table].status == "unavailable"
        })
        if unavailable_filtered:
            raise ApiError(
                503, "decoration_unavailable",
                "cannot filter on "
                f"{', '.join(unavailable_filtered)}: the table could not be "
                "loaded, so a filtered result would be wrong rather than "
                "partial",
                hint="retry shortly, or drop the predicate to browse the "
                     "rest of the columns",
                details={"tables": unavailable_filtered, "service": "cave"},
            )

        # --- post-merge filter ---------------------------------------------
        if dec_filters:
            try:
                with timer("post_merge_filter"):
                    df = apply_cell_filters(df, dec_filters)
            except ValueError as exc:
                raise ApiError(
                    422, "dec_filter_unknown_column", str(exc),
                    hint="check the column name against the attached table's "
                         "columns in `column_groups`",
                ) from exc

        statuses = [snapshots[t].status for t in decoration_tables if t in snapshots]
        rollup = (
            "degraded" if any(st == "unavailable" for st in statuses)
            else "stale" if any(st == "stale" for st in statuses)
            else "fresh"
        )
        # --- SWR revalidation ticket (conditional) --------------------------
        #
        # Minted only when NO merged-column filter is active. That is a
        # correctness condition, not a size one: under post-merge filtering
        # the response *is* the filtered row set, so a delta can flip a
        # filtered column such that a served row no longer satisfies the
        # predicate — and it can never surface a row that now matches,
        # because that row was never sent. The only honest response to
        # "decorations moved" there is a refetch, so we report `stale` and
        # let the SPA disclose it.
        stale_served_at = {
            name: snap.fetched_at
            for name, snap in snapshots.items()
            if snap.status == "stale" and snap.fetched_at is not None
        }
        revalidation = None
        distinct_roots = {rid for rid in join_ids if rid is not None}
        if (
            not dec_filters
            and stale_served_at
            and 0 < len(distinct_roots) <= _TICKET_MAX_ROOT_IDS
        ):
            # Only the stale tables' values need to be in `served`:
            # `mint_ticket` digests the poll-visible projection, which is
            # scoped to exactly those prefixes.
            stale_records = {
                name: lookup_records(snapshots[name].rows, distinct_roots)
                for name in stale_served_at
            }
            served: dict[int, dict] = {}
            for rid in distinct_roots:
                record: dict = {}
                for name in stale_served_at:
                    for col, value in (stale_records[name].get(rid) or {}).items():
                        record[f"{name}.{col}"] = value
                served[rid] = record
            ticket_id = mint_table_ticket(
                ds=ds,
                mat_version=dec_mat_version,
                served=served,
                table_served_at=stale_served_at,
            )
            revalidation = {
                "ticket_id": ticket_id,
                "pending_root_ids": [str(rid) for rid in sorted(distinct_roots)],
                "poll_url": f"/api/v1/decorations/poll?ticket={ticket_id}",
            }

        decorations = {
            "join_column": join_column,
            "filters": [
                {
                    "table": c.table, "column": c.column,
                    "op": c.op, "value": c.value,
                }
                for c in dec_filters
            ],
            "join_column_dtype": dtype_warning or str(df[join_column].dtype),
            "mat_version_used": dec_mat_version_reported,
            "status": rollup,
            "tables": [
                {
                    "name": name,
                    "status": snapshots[name].status,
                    "columns": [f"{name}.{c}" for c in snapshots[name].columns],
                    # `rows_ambiguous` (from the merge) counts rows in THIS
                    # view whose root has several conflicting entries in the
                    # table, so no value can be shown. Reported separately
                    # from `rows_unmatched` on purpose: "this cell has no
                    # annotation" and "this table disagrees with itself about
                    # this cell" are different facts with the same visible
                    # symptom — a blank — and folding them together is what
                    # made the merged column impossible to interpret.
                    #
                    # `ambiguous_roots_in_table` is the table-wide figure, for
                    # anyone auditing the table itself rather than this view.
                    "ambiguous_roots_in_table": snapshots[name].ambiguous_root_count,
                    **merge_stats.get(name, {}),
                }
                for name in decoration_tables
                if name in snapshots
            ],
        }

    # Strip dynamic-annotation-engine bookkeeping columns:
    #   - `superceded_id`: points at the row that replaced this one. A row
    #     carrying a non-null value shouldn't be served at all (it's been
    #     replaced upstream); the deeper fix is to filter those rows out.
    #   - `deleted` / `deleted_ref`: the soft-delete tombstone flag (and
    #     its reference-table-join twin), internal-only.
    # The SPA has no use for any of these; drop them from the response in
    # all cases. `errors="ignore"` keeps this safe for tables and views
    # that don't have the columns in the first place.
    df = df.drop(
        columns=["superceded_id", "deleted", "deleted_ref"],
        errors="ignore",
    )

    # Stringify int64 id columns before serialization — see helper docstring.
    df = _stringify_id_columns(df)

    row_count = int(df.shape[0])
    # `limit_hit` is the SPA's signal that the response was truncated and
    # may be missing matching rows beyond the cap. The signal is necessarily
    # heuristic — CAVE doesn't return a separate "total matching count" we
    # could compare against — so we treat "exactly limit rows returned" as
    # "probably truncated." False negatives are possible (a table with
    # exactly 20,000 matching rows would falsely flag) but that's a rare
    # collision and the SPA's response (a partial-data disclosure pill) is
    # appropriate either way.
    limit_hit = scanned_count >= limit

    payload = {
        "datastack": ds,
        "table": table,
        "is_view": tq.is_view,
        "offset": offset,
        "limit": limit,
        "filters": filters,
        "scanned_count": scanned_count,
        # True when >=1 merged-column predicate ran. Load-bearing for the
        # SPA's pill: with this set, `row_count` is not even a lower bound
        # on how many rows match the base filters, because the predicate
        # was applied to an already-capped slice.
        "post_merge_filtered": bool(dec_filters),
        "row_count": row_count,
        "limit_hit": limit_hit,
        "columns": list(df.columns),
        "rows": df.to_dict(orient="records"),
    }
    if decorations is not None:
        payload["decorations"] = decorations
        # Base-table columns are left out: the SPA keeps its own bucketing
        # for those (`columnOrder.ts`) and only needs the attached groups.
        payload["column_groups"] = column_groups
        payload["decoration_revalidation"] = revalidation
        # Advisory marker for the SPA's "may be stale" hint. When a ticket
        # was minted the SPA will correct the values via the poll, so the
        # bundle is only *reported* stale when it cannot.
        if decorations["status"] != "fresh" and revalidation is None:
            payload["decoration_status"] = "stale"
        elif revalidation is None:
            payload["decoration_status"] = "fresh"
    return jsonify(payload)
