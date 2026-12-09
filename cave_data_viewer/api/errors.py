import logging
from typing import Any

from flask import Flask, has_request_context, jsonify, request
from pydantic import BaseModel
from werkzeug.exceptions import HTTPException

logger = logging.getLogger("cdv.errors")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, *,
                 hint: str | None = None, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}


class ApiErrorBody(BaseModel):
    code: str
    message: str
    hint: str | None = None
    details: dict[str, Any] = {}


def _request_id() -> str:
    """The current request's correlation id, or a fresh one outside a
    request context. Every error body, error log line and the
    ``X-Request-Id`` response header must agree on this value — that
    agreement is the whole point of the id."""
    from .services.observability import current_request_id, new_request_id

    return current_request_id() or new_request_id()


def register_error_handlers(app: Flask) -> None:

    @app.errorhandler(ApiError)
    def _handle_api_error(err: ApiError):
        # Stamped here rather than at each raise site: there are dozens of
        # `raise ApiError(...)` calls and every one of them should be
        # joinable to a log line, including the 4xx ones a user is most
        # likely to screenshot.
        details = dict(err.details)
        details.setdefault("request_id", _request_id())
        # 5xx from an explicit raise still deserves a log line — the
        # unhandled-exception handler below never sees these. 4xx is logged
        # too, at WARNING: a 422 that a user hits repeatedly (a filter
        # predicate referencing an unloaded column, say) is otherwise
        # completely invisible server-side, leaving only an opaque status
        # code in the access log with no way to recover the reason.
        logger.log(
            logging.ERROR if err.status >= 500 else logging.WARNING,
            "api_error code=%s status=%s message=%s",
            err.code,
            err.status,
            err.message,
            extra={"error_code": err.code, "status": err.status},
        )
        body = ApiErrorBody(code=err.code, message=err.message,
                            hint=err.hint, details=details)
        return jsonify(body.model_dump()), err.status

    @app.errorhandler(HTTPException)
    def _handle_http(err: HTTPException):
        body = ApiErrorBody(code=f"http_{err.code}", message=err.description or err.name)
        return jsonify(body.model_dump()), err.code

    @app.errorhandler(Exception)
    def _handle_unhandled(err: Exception):
        """Last-resort handler.

        Two things it must do that the previous one-liner didn't:

        1. **Log.** Registering any ``Exception`` handler stops Flask
           from calling ``log_exception``, so before this every 500 was
           silently swallowed — no traceback anywhere.
        2. **Not relay ``str(err)``.** Unhandled exception text routinely
           carries internal hostnames, file paths and query fragments.
           The client gets a request id instead; the same id is on the
           logged traceback, so an operator can join the two.

        Transport failures that reached here unclassified (a background
        path that didn't wrap its CAVE/GCS call) are still recognised as
        an outage and answered 503 rather than 500.
        """
        # Imported here rather than at module scope: `services.upstream`
        # imports `ApiError` from this module.
        from .services.upstream import classify_upstream_error, dev_error_details

        request_id = _request_id()
        logger.error(
            "unhandled_exception",
            exc_info=err,
            extra={
                "request_id": request_id,
                "method": request.method if has_request_context() else "-",
                "path": request.path if has_request_context() else "-",
            },
        )
        classified = classify_upstream_error(err)
        if classified is not None:
            details = dict(classified.details)
            details["request_id"] = request_id
            body = ApiErrorBody(
                code=classified.code,
                message=classified.message,
                hint=classified.hint,
                details=details,
            )
            return jsonify(body.model_dump()), classified.status

        details = {"request_id": request_id}
        details.update(dev_error_details(err))
        body = ApiErrorBody(
            code="internal_error",
            message="Internal server error",
            details=details,
        )
        return jsonify(body.model_dump()), 500
