import re

from cachetools.keys import hashkey
from flask import Blueprint, current_app, jsonify, request
from pydantic import BaseModel, ConfigDict, ValidationError

from ..auth import auth_required
from ..errors import ApiError
from ._helpers import (
    bind_request_context,
    make_request_client_factory,
    raise_upstream_or_502,
)
from ..services.cache_accessors import get_table_meta_cache
from ..services.datastack_config import (
    aligned_volume_config_for,
    check_live_allowed,
    load_datastack_config,
    resolve_synapse_config,
)
from ..services.keys import is_live
from ..services.neuron import NeuronQuery, connectivity_bundle, suggest_current_root
from ..services.spatial import build_spatial_provider
from ..services.timing import timer

bp = Blueprint("connectivity", __name__, url_prefix="/datastacks")


# --- request-body validation -------------------------------------------------
#
# Three body fields are power-user knobs that flow more or less straight
# into a pandas / CAVE call: `decoration_tables` becomes one CAVE query
# each, `synapse_aggregation_rules` becomes `groupby[col].agg(name)`, and
# `synapse_columns` becomes a projection. Each gets a shape + size + value
# check here so the failure mode is a 422 rather than N upstream queries
# or an arbitrary pandas method dispatched by name.

# Each named decoration table costs one CAVE round-trip on a cold cache.
# The SPA offers a handful; 16 is generous headroom for a saved recipe.
_MAX_DECORATION_TABLES = 16

# CAVE table / view names. Deliberately narrow — the value is
# interpolated into upstream query calls.
_TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")

# Column identifiers, used to index a DataFrame.
_COLUMN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

_MAX_AGGREGATION_RULES = 16
_MAX_SYNAPSE_COLUMNS = 32

# pandas' `.agg()` dispatches a bare string to a method on the groupby
# object, so an unconstrained value is "call any method by name from the
# request body". This is the allowlist of aggregations that are
# meaningful over a synapse column.
_ALLOWED_AGGS = frozenset({"sum", "mean", "median", "min", "max", "count", "std"})


class _AggregationRuleModel(BaseModel):
    """One `{column, agg}` synapse-aggregation rule from the request body."""

    model_config = ConfigDict(extra="forbid")

    column: str
    agg: str


def _validate_decoration_tables(ds: str, mat_version, raw) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(
            422, "invalid_decoration_tables", "decoration_tables must be a list"
        )
    if len(raw) > _MAX_DECORATION_TABLES:
        raise ApiError(
            422,
            "invalid_decoration_tables",
            f"At most {_MAX_DECORATION_TABLES} decoration tables per request; "
            f"got {len(raw)}.",
        )
    tables: list[str] = []
    for name in raw:
        if not isinstance(name, str) or not _TABLE_NAME_RE.match(name):
            raise ApiError(
                422,
                "invalid_decoration_tables",
                f"decoration table name is not a valid CAVE table name: {name!r}",
            )
        if name not in tables:
            tables.append(name)
    _reject_unknown_decoration_tables(ds, mat_version, tables)
    return tables


def _reject_unknown_decoration_tables(ds: str, mat_version, tables: list[str]) -> None:
    """Membership-check against the datastack's real table/view list.

    The per-datastack YAML has no allowlist of decoration tables — any
    CAVE table can be attached, and nothing in the config declares which
    ones are permitted. So the authority is CAVE's own table set, which
    `/datastacks/<ds>/tables` has already fetched and
    cached under `dcv_table_meta_cache` (the SPA always loads it before
    it can offer a decoration picker).

    Deliberately a cache-only check: on a cold cache we skip validation
    rather than pay an extra CAVE round-trip inside every
    `/connectivity` request. An unknown name then fails as it always
    did, at the decoration query itself.
    """
    if not tables:
        return
    known = _cached_table_names(ds, mat_version)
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


def _cached_table_names(ds: str, mat_version) -> set[str] | None:
    """Table + view names for `(ds, mat_version)`, or None if not cached."""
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
    return {item.get("name") for item in items if item.get("name")}


def _validate_aggregation_rules(raw) -> dict[str, dict]:
    if not isinstance(raw, dict):
        raise ApiError(
            422,
            "invalid_aggregation_rules",
            "synapse_aggregation_rules must be an object of "
            "{output_name: {column, agg}}",
        )
    if len(raw) > _MAX_AGGREGATION_RULES:
        raise ApiError(
            422,
            "invalid_aggregation_rules",
            f"At most {_MAX_AGGREGATION_RULES} aggregation rules per request; "
            f"got {len(raw)}.",
        )
    out: dict[str, dict] = {}
    for name, rule in raw.items():
        if not isinstance(name, str) or not _COLUMN_NAME_RE.match(name):
            raise ApiError(
                422,
                "invalid_aggregation_rules",
                f"aggregation rule name is not a valid column name: {name!r}",
            )
        try:
            parsed = _AggregationRuleModel.model_validate(rule)
        except ValidationError as exc:
            raise ApiError(
                422,
                "invalid_aggregation_rules",
                f"aggregation rule {name!r} must be {{column, agg}}",
                details={"errors": exc.errors(include_url=False)},
            ) from exc
        if not _COLUMN_NAME_RE.match(parsed.column):
            raise ApiError(
                422,
                "invalid_aggregation_rules",
                f"aggregation rule {name!r} names an invalid column: "
                f"{parsed.column!r}",
            )
        if parsed.agg not in _ALLOWED_AGGS:
            raise ApiError(
                422,
                "invalid_aggregation_rules",
                f"aggregation rule {name!r} uses unsupported agg "
                f"{parsed.agg!r}",
                hint=f"allowed: {', '.join(sorted(_ALLOWED_AGGS))}",
            )
        out[name] = parsed.model_dump()
    return out


def _validate_synapse_columns(raw) -> list[str]:
    if not isinstance(raw, list):
        raise ApiError(
            422, "invalid_synapse_columns", "synapse_columns must be a list"
        )
    if len(raw) > _MAX_SYNAPSE_COLUMNS:
        raise ApiError(
            422,
            "invalid_synapse_columns",
            f"At most {_MAX_SYNAPSE_COLUMNS} synapse columns per request; "
            f"got {len(raw)}.",
        )
    for col in raw:
        if not isinstance(col, str) or not _COLUMN_NAME_RE.match(col):
            raise ApiError(
                422,
                "invalid_synapse_columns",
                f"synapse column is not a valid column name: {col!r}",
            )
    return list(raw)


@bp.route("/<ds>/neuron/<int:root_id>/connectivity", methods=["POST"])
@auth_required
def connectivity(ds: str, root_id: int):
    body = request.get_json(silent=True) or {}
    include = body.get("include")
    mat_version = request.args.get("mat_version") or None
    bind_request_context(ds, mat_version, root_id=str(root_id))

    try:
        check_live_allowed(ds, mat_version)
    except ValueError as exc:
        raise ApiError(422, "live_mode_disallowed", str(exc)) from exc

    # Body validation runs before any CAVEclient construction so a
    # malformed request costs zero upstream calls.
    decoration_tables = _validate_decoration_tables(
        ds, mat_version, body.get("decoration_tables")
    )
    raw_rules = body.get("synapse_aggregation_rules")
    # Config-derived defaults are trusted (an operator wrote the YAML and
    # `cdv-check-config` validates it); only the per-request override
    # goes through the strict validators.
    override_rules = _validate_aggregation_rules(raw_rules) if raw_rules else None
    override_columns = (
        _validate_synapse_columns(body["synapse_columns"])
        if "synapse_columns" in body
        else None
    )

    # Endpoint setup: CAVEclient instantiation, datastack/aligned-volume
    # YAML resolution, NeuronQuery construction, spatial provider build.
    # Each piece is fast individually but the CAVEclient constructor in
    # particular has historically taken 50–200ms (auth-server discovery
    # + the http session warmup). Without this timer that cost lands in
    # `processing_ms` reading like in-process compute, which is misleading.
    with timer("endpoint_setup"):
        cfg = load_datastack_config(ds)

        # The background revalidator runs after the request context is gone
        # and needs the client factory to outlive it; make_request_client_factory
        # captures auth state at construction time so the closure stays usable
        # (no silent cave-secret fallback in production).
        client_factory = make_request_client_factory(ds, mat_version)
        try:
            client = client_factory()
        except ValueError as exc:
            raise ApiError(401, "no_auth_token", str(exc)) from exc
        # Aligned-volume config carries spatial transform + synapse defaults.
        # `minnie65_public` and `minnie65_phase3_v1` share `minnie65_phase3` so
        # they pick up identical transform / depth_range / layer guides AND
        # synapse conventions without duplicate YAML. Volumes without a
        # configured aligned_volumes/*.yaml (e.g. brain_and_nerve_cord) fall
        # back to schema defaults and rely on the datastack YAML's `synapse:`
        # block for any non-default conventions.
        av_cfg = aligned_volume_config_for(ds, client)
        syn_cfg = resolve_synapse_config(av_cfg, cfg)
        # Per-request body can still override the resolved aggregation rules /
        # column projection — power-user knob for ad-hoc queries that the
        # datastack YAML doesn't anticipate.
        rules = (
            override_rules
            if override_rules is not None
            else syn_cfg.aggregation_rules_for_neuron_query()
        )
        synapse_columns = (
            override_columns
            if override_columns is not None
            else syn_cfg.merged_columns()
        )
        nq = NeuronQuery(
            client,
            root_id=root_id,
            datastack=ds,
            mat_version=mat_version,
            synapse_aggregation_rules=rules,
            synapse_columns=synapse_columns,
            synapse_position_prefix=syn_cfg.position_prefix,
        )
        bundle_kwargs = dict(
            include=include,
            decoration_tables=decoration_tables,
            client_factory=client_factory,
            spatial_provider=build_spatial_provider(av_cfg.spatial),
            max_partners=current_app.config["MAX_PARTNERS"],
        )
    try:
        payload = connectivity_bundle(nq, **bundle_kwargs)
    except ValueError as exc:
        raise ApiError(409, "neuron_query_failed", str(exc)) from exc
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")

    # Stale-root translation. When both partner directions come back
    # empty, the most likely cause is that root_id was edited away by
    # proofreading after the user obtained it. Ask the chunkedgraph for
    # the current equivalent root at the request's pinned timestamp
    # (live) or the version's snapshot time (materialized). If the
    # chunkedgraph suggests a different root, re-run the bundle with
    # the new id and surface `root_id_updated` so the SPA can update
    # the URL + show a toast.
    #
    # No proactive check: the translation only fires when the request
    # has already paid an "empty bundle" cost (synapse fetches at the
    # cold root, both empty → fast). The retry is the path that does
    # the real work.
    pin_empty = not payload.get("partners_in")
    pout_empty = not payload.get("partners_out")
    if pin_empty and pout_empty:
        suggested = suggest_current_root(client, root_id, mat_version=mat_version)
        if suggested is not None and suggested != root_id:
            nq2 = NeuronQuery(
                client,
                root_id=suggested,
                datastack=ds,
                mat_version=mat_version,
                synapse_aggregation_rules=rules,
                synapse_columns=synapse_columns,
                synapse_position_prefix=syn_cfg.position_prefix,
            )
            try:
                payload = connectivity_bundle(nq2, **bundle_kwargs)
            except Exception as exc:
                # Re-run failed; serve the original empty bundle but
                # still flag the suggestion so the SPA can surface it.
                raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")
            payload["root_id_updated"] = {
                "original": str(root_id),
                "current": str(suggested),
                "reason": "empty_partners_at_pinned_timestamp",
            }

    # Wrap jsonify to surface serialization cost. The NumpyJSONProvider's
    # `pd.NA → None` rule + per-key Python iteration over a 5K-partner
    # response is potentially non-trivial.
    with timer("jsonify"):
        return jsonify(payload)
