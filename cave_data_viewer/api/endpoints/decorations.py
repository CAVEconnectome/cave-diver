from flask import Blueprint, jsonify, request

from ..auth import auth_required, require_datastack_view
from ..errors import ApiError
from ..services.decoration import get_decoration_service

bp = Blueprint("decorations", __name__, url_prefix="/decorations")


@bp.route("/poll", methods=["GET"])
@auth_required
def poll():
    ticket_id = request.args.get("ticket")
    if not ticket_id:
        raise ApiError(422, "missing_ticket", "ticket query param is required")
    service = get_decoration_service()
    # The route carries no datastack — the ticket does. A ticket id is an
    # unguessable uuid, but it can travel (logs, a shared HAR), and a poll
    # returns decoration rows, so it gets the same `view` gate as the
    # request that minted it. An unknown ticket has no datastack to check
    # and no data to return; it falls through to `status: unknown`.
    ds = service.ticket_datastack(ticket_id)
    if ds is not None:
        denied = require_datastack_view(ds)
        if denied is not None:
            return denied
    return jsonify(service.poll_ticket(ticket_id))
