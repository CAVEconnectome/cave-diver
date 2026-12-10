"""Upstream-unavailable classification.

"The upstream services are just down" is a distinct operational state
from "this API mishandled your request", and the SPA should be able to
tell them apart without string-matching an error message. This module
turns transport-level failures raised anywhere under a request into a
structured ``503 upstream_unavailable`` :class:`ApiError` carrying
``details.service`` (``"cave"`` or ``"gcs"``).

Design notes:

- The classifier walks ``__cause__`` / ``__context__`` so a wrapper
  (``BlobStoreError``, ``RuntimeError("refresh failed")``) still resolves
  to the transport exception underneath.
- It NEVER raises. A classifier that blows up inside an error handler
  turns a 503 into an unhandled 500, which is the exact failure mode it
  exists to prevent.
- 4xx responses from CAVE are deliberately NOT classified: a 404 for a
  missing table is a request problem, not an outage. Those keep the
  502 relay shape (with the raw upstream text sanitised out).
- Third-party imports are guarded: ``google.*`` is an optional dependency
  path (GCS L2 cache), and the classifier must work in deployments that
  never installed it.
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from ..auth import is_dev_bypass
from ..errors import ApiError
from .observability import current_request_id
from .observability import new_request_id as _new_id

_LOG = logging.getLogger("cdv.upstream")

# `google.api_core` / `google.auth` exception classes that mean "the
# storage backend is unreachable or gave up", as opposed to a
# permission / not-found / bad-request problem which is our fault.
_GOOGLE_UNAVAILABLE_NAMES = frozenset(
    {
        "ServiceUnavailable",
        "DeadlineExceeded",
        "RetryError",
        "GatewayTimeout",
        "InternalServerError",
        "TransportError",
    }
)

# urllib3 transport failures. `MaxRetryError` / `NewConnectionError` are
# what a black-holed or refused host produce underneath requests;
# Connect/ReadTimeoutError are the timeout safety net firing.
_URLLIB3_UNAVAILABLE_NAMES = frozenset(
    {
        "MaxRetryError",
        "NewConnectionError",
        "ConnectTimeoutError",
        "ReadTimeoutError",
        "ProtocolError",
    }
)

_SERVICE_LABELS = {"cave": "CAVE", "gcs": "Cloud Storage"}


def new_request_id() -> str:
    """The correlation id shared by the client-visible error body, the
    ``X-Request-Id`` response header and the server-side log line.

    Inside a request that is *the* request's id (assigned by
    ``observability.init_observability``), so the three always agree.
    Outside one — a background revalidation thread, a CLI tool — there is
    nothing to correlate with, so a fresh id is minted.
    """
    return current_request_id() or _new_id()


def dev_error_details(exc: BaseException) -> dict[str, Any]:
    """Raw exception text, but only under dev auth bypass.

    Production error bodies must not relay upstream text — it leaks
    internal hostnames, SQL fragments and occasionally tokens. In dev
    the same text is the fastest path to a diagnosis.
    """
    if not is_dev_bypass():
        return {}
    return {"error": f"{type(exc).__name__}: {exc}"}


def _exception_chain(exc: BaseException, *, max_depth: int = 12) -> list[BaseException]:
    """``exc`` plus its ``__cause__`` / ``__context__`` ancestry.

    Bounded and cycle-guarded: exception chains are usually two or three
    deep, but a self-referential ``__context__`` would otherwise spin
    forever inside an error handler.
    """
    out: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and len(out) < max_depth:
        if id(current) in seen:
            break
        seen.add(id(current))
        out.append(current)
        current = current.__cause__ or current.__context__
    return out


def _response_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    return None


def _matches_unavailable(exc: BaseException) -> bool:
    """True when this single exception is a transport-level outage."""
    module = type(exc).__module__ or ""
    name = type(exc).__name__

    try:
        import requests
    except Exception:  # pragma: no cover - requests is a hard dependency
        requests = None  # type: ignore[assignment]

    if requests is not None:
        if isinstance(
            exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
        ):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            # caveclient raises `requests.HTTPError(msg, response=r)` from
            # `caveclient.base._raise_for_status`, so a 5xx from any CAVE
            # service lands here. 4xx stays unclassified on purpose.
            status = _response_status(exc)
            return status is not None and 500 <= status < 600

    if module.startswith("urllib3") and name in _URLLIB3_UNAVAILABLE_NAMES:
        return True

    if module.startswith("google") and name in _GOOGLE_UNAVAILABLE_NAMES:
        return True

    return False


def _service_for_chain(chain: list[BaseException]) -> str:
    """`gcs` when anything in the chain came from the storage stack.

    Checked across the whole chain rather than just the matching link
    because google-cloud-storage wraps `requests` — a bare
    ``ConnectionError`` under a ``BlobStoreError`` is a GCS outage, not
    a CAVE one.
    """
    for exc in chain:
        module = type(exc).__module__ or ""
        if module.startswith("google"):
            return "gcs"
        if module.endswith("services.blob_store") or module.endswith(
            "services.object_store"
        ):
            return "gcs"
    return "cave"


def classify_upstream_error(exc: BaseException) -> ApiError | None:
    """Map a transport failure to ``503 upstream_unavailable``.

    Returns ``None`` for anything that isn't an upstream outage —
    including 4xx responses from CAVE, which are request-shaped
    problems. Never raises.
    """
    try:
        chain = _exception_chain(exc)
        match = next((e for e in chain if _matches_unavailable(e)), None)
        if match is None:
            return None
        service = _service_for_chain(chain)
        label = _SERVICE_LABELS.get(service, service)
        # WARNING, not ERROR: an upstream outage is not this service
        # misbehaving, but it is the single most common cause of a user
        # reporting "the tool is broken", so it must be greppable by the
        # request id the user was shown.
        _LOG.warning(
            "upstream_unavailable",
            extra={
                "upstream_service": service,
                "reason": type(match).__name__,
                "request_id": new_request_id(),
            },
        )
        return ApiError(
            503,
            "upstream_unavailable",
            f"{label} is currently unreachable",
            hint="Try again shortly.",
            details={"service": service, "reason": type(match).__name__},
        )
    except Exception:  # pragma: no cover - defensive; classifier must not raise
        _LOG.exception("classify_upstream_error failed")
        return None


def raise_upstream_or_502(
    exc: BaseException,
    code: str,
    message: str,
    *,
    status: int = 502,
    logger: logging.Logger | None = None,
) -> NoReturn:
    """Single exit point for the "a call to CAVE/GCS blew up" sites.

    Either re-raises as a structured 503 (upstream is down) or as a
    sanitised `status` (502 by default; the recipe-storage sites use 500)
    whose body carries only the exception class name and a request id —
    the full text goes to the server log under that same id. Raw text is
    echoed to the client only under dev auth bypass.
    """
    if isinstance(exc, ApiError):
        # Already a structured, deliberate refusal raised below a broad
        # `except Exception` (e.g. `decoration_table_not_allowed` from a
        # whole-table reader) — re-wrapping it as a 502 would hide it.
        raise exc
    classified = classify_upstream_error(exc)
    if classified is not None:
        raise classified from exc
    request_id = new_request_id()
    # `exc_info=exc` rather than `.exception()`: the traceback must be
    # attached even when a caller invokes this outside an `except` block.
    (logger or _LOG).error(
        "upstream_call_failed",
        exc_info=exc,
        extra={
            "error_code": code,
            "request_id": request_id,
            "detail": message,
        },
    )
    details: dict[str, Any] = {
        "reason": type(exc).__name__,
        "request_id": request_id,
    }
    details.update(dev_error_details(exc))
    raise ApiError(status, code, message, details=details) from exc
