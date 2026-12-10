from concurrent.futures import ThreadPoolExecutor

from cachetools.keys import hashkey
from flask import Blueprint, current_app, jsonify, request

from ..auth import auth_required, can_view_datastack, datastack_view_required
from ..errors import ApiError
from ._helpers import (
    bind_request_context,
    mat_version_arg_or_422,
    raise_upstream_or_502,
    request_client_or_401,
)
from ..services.cache_accessors import get_table_meta_cache
from ..services.datastack_config import (
    cached_datastack_info,
    latest_valid_mat_version,
    list_configured_datastacks,
    load_datastack_config,
)
from ..services.decoration_tables import disallowed_decoration_tables
from ..services.keys import is_live
from ..services.timing import timer

bp = Blueprint("datastacks", __name__, url_prefix="/datastacks")


@bp.route("", methods=["GET"])
@bp.route("/", methods=["GET"])
@auth_required
def list_datastacks():
    """Datastacks the SPA picker should offer.

    Source of truth is the set of `<datastack>.yaml` files discoverable
    via :func:`list_configured_datastacks` — the same locations the
    per-datastack loader searches — narrowed to the ones the caller may
    view, so the picker never offers a datastack whose every request would
    403. This is a convenience filter, not the gate: the gate is
    `@datastack_view_required` on each `<ds>` route. A datastack whose only
    obstacle is an unaccepted terms-of-service stays listed (see
    `can_view_datastack`).
    """
    return jsonify(
        {
            "datastacks": [
                ds for ds in list_configured_datastacks() if can_view_datastack(ds)
            ]
        }
    )


@bp.route("/<ds>/info")
@datastack_view_required
def info(ds: str):
    mat_version = request.args.get("mat_version") or None
    bind_request_context(ds, mat_version)
    client = request_client_or_401(ds, mat_version)
    # 24h cache covers all the fields below; a warm pod serves /info
    # without an info-service round-trip. None if CAVE's info service
    # is unreachable or the datastack is unconfigured — we still return
    # a useful payload (datastack name + live_mode) so the SPA doesn't
    # crash on partial responses.
    info_dict = cached_datastack_info(ds, client) or {}
    cfg = load_datastack_config(ds)
    return jsonify(
        {
            "datastack": ds,
            "aligned_volume": info_dict.get("aligned_volume", {}),
            "viewer_site": info_dict.get("viewer_site"),
            "soma_table": info_dict.get("soma_table"),
            "synapse_table": info_dict.get("synapse_table"),
            "voxel_resolution": info_dict.get("viewer_resolution_x")
            and [
                info_dict.get("viewer_resolution_x"),
                info_dict.get("viewer_resolution_y"),
                info_dict.get("viewer_resolution_z"),
            ],
            "live_mode": cfg.live_mode,
        }
    )


@bp.route("/<ds>/versions")
@datastack_view_required
def versions(ds: str):
    bind_request_context(ds)
    cache = get_table_meta_cache()
    cache_key = hashkey("versions", ds)
    hit = cache.get(cache_key)
    if hit is not None:
        return jsonify(hit[0])
    mat_version = request.args.get("mat_version") or None
    try:
        client = request_client_or_401(ds, mat_version)
        with timer("versions_query"):
            metadata = client.materialize.get_versions_metadata()
    except ApiError:
        raise
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")
    out = []
    for entry in metadata:
        out.append(
            {
                "version": entry["version"],
                "expires_on": entry["expires_on"].isoformat()
                if entry.get("expires_on")
                else None,
                "valid": entry.get("valid", True),
            }
        )
    out.sort(key=lambda v: v["version"], reverse=True)
    payload = {"versions": out}
    cache.set(cache_key, payload)
    return jsonify(payload)


# Fields surfaced on the table-list response. Restricting the projection at
# this layer (rather than passing every metadata field through) keeps the SPA
# contract narrow — adding a field upstream in CAVE doesn't accidentally
# leak through, and the wire payload stays tight even when the metadata dict
# carries permission flags / internal bookkeeping we don't need.
_METADATA_FIELDS = ("description", "schema_type", "reference_table", "voxel_resolution")


def _project_metadata(meta: dict) -> dict:
    """Pull just the SPA-facing fields from a CAVE metadata dict."""
    out = {k: meta.get(k) for k in _METADATA_FIELDS}
    # row_count surfaces as `valid_row_count` upstream; rename to the shorter
    # form for the wire so the SPA can reuse it across tables and views
    # (views have row counts under the same key in the view-metadata API).
    if meta.get("valid_row_count") is not None:
        out["row_count"] = int(meta["valid_row_count"])
    else:
        out["row_count"] = None
    return out


# Per-view metadata fetch is serial in CAVEclient (no batch endpoint), so we
# parallelize across views and cache each result individually. Pool size is
# small enough not to hammer CAVE on datastacks with dozens of views.
_VIEW_METADATA_WORKERS = 8


def _fetch_view_metadata(
    client, cache, ds: str, mat_version: int, view_name: str
) -> dict | None:
    """Fetch one view's metadata and project it. Caches per-(ds, mv, view)
    so a future request hits the per-view cache even if the list-level
    cache rolls over. Failures return None and are NOT cached — descriptions
    aren't critical, so we'd rather retry than serve a stale negative.
    """
    cache_key = hashkey("view_metadata", ds, mat_version, view_name)
    hit = cache.get(cache_key)
    if hit is not None:
        return hit[0]
    try:
        meta = client.materialize.get_view_metadata(view_name)
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    projected = _project_metadata(meta)
    cache.set(cache_key, projected)
    return projected


@bp.route("/<ds>/tables")
@datastack_view_required
def tables(ds: str):
    cache = get_table_meta_cache()
    # Parse once, up front: `?mat_version=v661` used to reach the bare
    # `int(mv_raw)` calls below (cache key, and the non-live branch) and
    # escape as a 500. `mat_version_arg_or_422` yields the
    # int / "live" / None tri-state or a 422 `invalid_mat_version`.
    mv_raw = mat_version_arg_or_422()
    live_mode = is_live(mv_raw)
    bind_request_context(ds, mv_raw)
    # Cache key uses the literal request mode ("live" or the integer version)
    # so live and v<N> stay separate cache entries — the response payload
    # mirrors the requested `mat_version` field and we don't want one to
    # poison the other even when their internal table set is the same.
    cache_key = hashkey("tables_and_views", ds, "live" if live_mode else mv_raw)
    hit = cache.get(cache_key)
    if hit is not None:
        return jsonify(_with_decoratable(ds, hit[0], mv_raw))
    try:
        client = request_client_or_401(ds, mv_raw)
    except ApiError:
        raise
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")

    # Live-mode substitution. CAVE doesn't surface a stable "live" table set
    # (views are unavailable; descriptions need a version); pinning the
    # listing to the latest valid mat version is "close enough for a front
    # end" — the user requested a browsing view, not a precise snapshot of
    # the live state. The response still reports `mat_version: null` so the
    # SPA URL stays canonical (`?mv=live`); only the internal CAVE call uses
    # the substituted version.
    effective_version: int | None
    if live_mode:
        with timer("mat_versions_query"):
            effective_version = latest_valid_mat_version(client)
        if effective_version is None:
            raise ApiError(
                502,
                "no_valid_mat_versions",
                f"No valid materialization versions available for datastack {ds!r} — "
                f"cannot resolve 'live' to a concrete table set.",
            )
        client.materialize.version = effective_version
    else:
        # Already an int — `mat_version_arg_or_422` did the coercion.
        effective_version = mv_raw

    try:
        with timer("tables_query"):
            table_names = client.materialize.get_tables()
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")

    # Fetch table metadata in one batch call against the effective version.
    # Failures are non-fatal — the table list is more important than the
    # description sidecar.
    table_meta_by_name: dict[str, dict] = {}
    try:
        with timer("tables_metadata_query"):
            entries = client.materialize.get_tables_metadata(version=effective_version)
        for entry in entries:
            name = entry.get("table_name")
            if name:
                table_meta_by_name[name] = entry
    except Exception:
        table_meta_by_name = {}

    items: list[dict] = []
    for name in sorted(table_names):
        item = {"name": name, "kind": "table"}
        meta = table_meta_by_name.get(name)
        if meta:
            item.update(_project_metadata(meta))
        items.append(item)

    # Views are listed only for explicit-version requests. In live mode we
    # deliberately skip them: CAVE doesn't support live_query against views
    # (joins require a materialized snapshot), so a view that appears in
    # the listing would only confuse the user when clicking it falls back
    # to a stale-by-construction integer version. Tables in live mode use
    # live_query natively, so they're listed unchanged.
    if not live_mode:
        try:
            with timer("views_query"):
                view_names = client.materialize.get_views()
        except Exception:
            view_names = []
        view_names = sorted(view_names)
        if view_names:
            # One stage for the whole fan-out rather than one per view: the
            # pool workers run outside the request context, where `timer` is
            # a no-op, and wall time is the honest number here anyway —
            # summing N parallel per-view calls would overstate `cave_ms`.
            with timer("view_metadata_query"), ThreadPoolExecutor(
                max_workers=min(_VIEW_METADATA_WORKERS, len(view_names))
            ) as pool:
                view_meta = list(
                    pool.map(
                        lambda v: _fetch_view_metadata(
                            client, cache, ds, effective_version, v
                        ),
                        view_names,
                    )
                )
            for name, meta in zip(view_names, view_meta):
                item = {"name": name, "kind": "view"}
                if meta:
                    item.update(meta)
                items.append(item)
    # Mirror the requested mode in the response so the SPA's "tables (live)"
    # / "v<N>" hint reads correctly. The `effective_version` field discloses
    # the substituted version when live was requested — handy for debugging
    # and for the SPA to show "showing v<N>" when it wants to.
    payload = {
        "tables": items,
        "mat_version": None if live_mode else effective_version,
        "effective_mat_version": effective_version,
    }
    cache.set(cache_key, payload)
    return jsonify(_with_decoratable(ds, payload, mv_raw))


def _with_decoratable(ds: str, payload: dict, mv_raw) -> dict:
    """Copy of a table-list payload with `decoratable` on every item.

    Computed per response rather than stored in the cached payload, so a
    YAML edit to `decoration_disallow` shows up without waiting out the
    table-list TTL. False for the datastack's decoration disallow list
    (tables *and* views) and its synapse table; the SPA hides those from
    decoration pickers but still lists them for browsing. The synapse
    table comes from the datastack-info cache; a client is built to warm
    it only when that cache is cold.
    """
    disallowed = disallowed_decoration_tables(
        ds, client_factory=lambda: request_client_or_401(ds, mv_raw)
    )
    items = [
        {**item, "decoratable": item.get("name") not in disallowed}
        for item in payload.get("tables") or []
    ]
    return {**payload, "tables": items}


@bp.route("/<ds>/tours")
@datastack_view_required
def tours(ds: str):
    """Operator-curated recipes for the landing page.

    Recipes come from the RecipeRegistry (per-file YAMLs under
    config/recipes/<ds>/). Examples are served separately by the
    /api/v1/examples endpoints — they are NOT included in this
    response.

    No URL minting on the server — the SPA owns URL construction so the
    URL-state conventions (`?ds`, `?mv`, `?root`, `?dec`, `?plots`,
    `?viz_<id>`, `?cells`, `?hide`, `?show`, `?coll`) live in one place.

    Auth-gated so the response inherits the same access policy as the
    rest of `/datastacks/<ds>/*`.
    """
    registry = current_app.extensions["dcv_recipe_registry"]
    return jsonify(
        {
            "datastack": ds,
            "recipes": registry.recipes(ds),
        }
    )


@bp.route("/<ds>/tables/<table>/values")
@datastack_view_required
def table_values(ds: str, table: str):
    """Full-table distinct-string-values lookup, used to populate the SPA's
    category filter dropdowns. Returns `{table, values: {col: [str, ...]}}`
    where each list is the complete universe for that string column.

    In live mode the call is run against the latest valid materialization
    version (CAVE doesn't expose this without a concrete version, and
    distinct-value sets are stable enough across versions that the
    substitution is honest — same trade-off as the table-listing endpoint).
    """
    mv_raw = request.args.get("mat_version") or None
    bind_request_context(ds, mv_raw, table=table)
    live_mode = is_live(mv_raw)
    client = request_client_or_401(ds, mv_raw)
    if live_mode:
        latest = latest_valid_mat_version(client)
        if latest is None:
            raise ApiError(
                502,
                "no_valid_mat_versions",
                f"No valid materialization versions available for {ds!r} — "
                f"cannot resolve 'live' to a unique-values lookup.",
            )
        client.materialize.version = latest
    # `dcv_unique_values_cache` is a `LayeredImmutableCache`: for
    # materialized versions the values are frozen at
    # `materialize.create()` time, so the cached entry is bit-identical
    # to a re-fetch. Bucket lifecycle handles expiry.
    #
    # Stores the bare `{column: [values]}` dict — the same shape
    # `services/categorical.py` writes — so both consumers share one
    # cache entry rather than racing on differently-prefixed keys.
    # The `{table, values}` payload is shaped here at read time.
    from ..services.cache_accessors import (
        get_unique_values_cache,
        unique_values_cache_key,
    )

    cache_version = client.materialize.version
    cache_key = unique_values_cache_key(ds, cache_version, table)
    cache = get_unique_values_cache()
    hit = cache.get(cache_key)
    if hit is not None:
        return jsonify({"table": table, "values": hit[0]})
    try:
        values = client.materialize.get_unique_string_values(table)
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")
    values = values or {}
    cache.set(cache_key, values)
    return jsonify({"table": table, "values": values})
