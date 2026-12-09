from flask import Blueprint, jsonify, request

from ..auth import datastack_view_required
from ..errors import ApiError
from ..services.cell_id import cell_ids_to_root_ids, root_ids_to_cell_ids
from ..services.datastack_config import check_live_allowed, load_datastack_config
from ._helpers import (
    bind_request_context,
    raise_upstream_or_502,
    request_client_or_401,
)

bp = Blueprint("cell_ids", __name__, url_prefix="/datastacks")


# One lookup batch is one CAVE query plus a dict comprehension, so the
# ceiling is about bounding the request body and the response dict, not
# about query cost. 10k matches the lasso / selection-bag caps elsewhere
# — the SPA never has more identities in hand than that.
_MAX_LOOKUP_IDS = 10_000


def _check_id_count(kind: str, ids: list) -> None:
    if len(ids) > _MAX_LOOKUP_IDS:
        raise ApiError(
            422,
            "too_many_ids",
            f"At most {_MAX_LOOKUP_IDS} {kind} per lookup; got {len(ids)}.",
            hint="Split the lookup into batches.",
        )


@bp.route("/<ds>/cell-ids/lookup", methods=["POST"])
@datastack_view_required
def lookup(ds: str):
    """Body: `{cell_ids?: [...], root_ids?: [...]}`. Returns the corresponding
    mapping(s), with unmapped entries set to null.

    Both directions in one endpoint so the SPA can post whichever it has;
    the response shape always carries both keys (one will be empty)."""
    body = request.get_json(silent=True) or {}
    cell_ids = body.get("cell_ids") or []
    root_ids = body.get("root_ids") or []
    if not cell_ids and not root_ids:
        raise ApiError(422, "missing_ids", "request body must include cell_ids or root_ids")
    if not isinstance(cell_ids, list) or not isinstance(root_ids, list):
        raise ApiError(422, "invalid_ids", "cell_ids and root_ids must be lists")
    _check_id_count("cell_ids", cell_ids)
    _check_id_count("root_ids", root_ids)

    mat_version = request.args.get("mat_version") or None
    bind_request_context(ds, mat_version)
    try:
        check_live_allowed(ds, mat_version)
    except ValueError as exc:
        raise ApiError(422, "live_mode_disallowed", str(exc)) from exc

    client = request_client_or_401(ds, mat_version)

    cfg = load_datastack_config(ds)

    forward: dict[str, str | None] = {}
    reverse: dict[str, str | None] = {}
    try:
        if cell_ids:
            mapping = cell_ids_to_root_ids(
                client=client, cfg=cfg, mat_version=mat_version,
                datastack=ds,
                cell_ids=[int(x) for x in cell_ids],
            )
            # Stringify root_ids for the wire (int64 / JS Number precision).
            forward = {str(k): (str(v) if v is not None else None) for k, v in mapping.items()}
        if root_ids:
            mapping = root_ids_to_cell_ids(
                client=client, cfg=cfg, mat_version=mat_version,
                datastack=ds,
                root_ids=[int(x) for x in root_ids],
            )
            reverse = {str(k): (str(v) if v is not None else None) for k, v in mapping.items()}
    except ValueError as exc:
        raise ApiError(422, "lookup_unavailable", str(exc)) from exc
    except Exception as exc:
        raise_upstream_or_502(exc, "cave_upstream", "CAVE request failed")

    return jsonify({"cell_to_root": forward, "root_to_cell": reverse})
