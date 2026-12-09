"""Request ids + structured JSON logging for a Flask + middle-auth service.

Deliberately dependency-free and free of any cave-diver import, because
CAVE tools are hard to debug and every one of them needs the same three
things. To lift this into another service (Tourguide, say):

1. Copy this file into that service's package (no other file is needed).
2. Call ``init_observability(app, service_name="tourguide")`` inside the
   app factory, as early as possible — before other ``before_request``
   hooks so they can already see ``g.request_id``.
3. Call ``log_context(**fields)`` anywhere inside a request to attach
   business identifiers (datastack, user id, ...) to every subsequent log
   record from that request, including the one your timing hook emits.

What you get:

- Every response carries an ``X-Request-Id`` header. If the caller (or an
  upstream load balancer) already supplied one, it is reused, so a
  request id chains across services and shows up in Cloud Logging next
  to the GCLB trace.
- Every log record on the root logger is one JSON object per line, with
  Cloud Logging's ``severity`` field so GCP renders the levels natively.
- ``request_id`` on every record emitted during a request, so "the user
  said error id ab12cd34ef56" is one grep away from the traceback, the
  timing line, and every warning in between.

One caveat worth knowing: the handler lives on the *root* logger, which is
process-wide. A process hosting two Flask apps gets one JSON handler and
one ``service`` name — whichever app initialized first. That is the right
trade for a service (one process, one service) and the reason a second
``init_observability`` call is a no-op rather than a second handler.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from flask import g, has_request_context, request

# Marker attribute stamped on the handler we install. A host application
# that already configured JSON logging (its own handler carrying this
# attribute, or a second `init_observability` call on another app in the
# same process) must not end up with two handlers writing every line
# twice.
_JSON_HANDLER_MARKER = "_observability_json_handler"

# Cloud Logging severity names. Python's level names line up one-to-one
# except that `WARN`/`FATAL` aliases must normalize.
_SEVERITY_BY_LEVEL = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}

# Attributes every LogRecord carries intrinsically. Anything on a record
# that is *not* in this set arrived via `extra={...}` (or via the context
# filter below) and is therefore a field the caller wants logged.
_RESERVED_RECORD_FIELDS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

# Fields the formatter renders itself, at fixed positions in the payload.
# Kept out of the "extras" sweep so they are not emitted twice.
_FORMATTER_OWNED_FIELDS = frozenset({"service", "request_id"})

_LOG_CONTEXT_KEY = "log_context"
_REQUEST_ID_KEY = "request_id"


# ---------------------------------------------------------------------------
# Formatter
# ---------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per line.

    Field order is deliberate — ``severity`` and ``time`` first so a raw
    ``tail -f`` is still readable by eye, then the identifying fields,
    then whatever the call site attached.

    Tolerant by construction: values that json cannot serialize are
    rendered via ``default=str`` rather than raising, because a logging
    call that explodes turns a diagnosable failure into two failures.
    """

    def __init__(self, *, service: str | None = None) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        payload: dict[str, Any] = {
            "severity": _SEVERITY_BY_LEVEL.get(record.levelno, record.levelname),
            "time": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        service = getattr(record, "service", None) or self.service
        if service:
            payload["service"] = service
        request_id = getattr(record, _REQUEST_ID_KEY, None)
        if request_id:
            payload[_REQUEST_ID_KEY] = request_id

        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_FIELDS or key in _FORMATTER_OWNED_FIELDS:
                continue
            if key.startswith("_"):
                continue
            payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exception"] = record.exc_text
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(payload, default=str)


# ---------------------------------------------------------------------------
# Context filter
# ---------------------------------------------------------------------------


class RequestContextFilter(logging.Filter):
    """Inject ``service``, ``request_id`` and the request's ``log_context``
    onto every record emitted while a request is being handled.

    A filter rather than a formatter concern so the fields are visible to
    any other handler a host attaches, and so records emitted from worker
    threads (which have no request context) simply pass through
    unannotated instead of raising.
    """

    def __init__(self, *, service: str) -> None:
        super().__init__()
        self.service = service

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "service"):
            record.service = self.service
        if not has_request_context():
            return True
        request_id = g.get(_REQUEST_ID_KEY)
        if request_id and not hasattr(record, _REQUEST_ID_KEY):
            record.request_id = request_id
        for key, value in (g.get(_LOG_CONTEXT_KEY) or {}).items():
            # Explicit `extra=` on the call site wins over the ambient
            # context, and a context key must never shadow an intrinsic
            # record attribute (`msg`, `name`, ...) — that would corrupt
            # the record for every other handler in the process.
            if key in _RESERVED_RECORD_FIELDS or hasattr(record, key):
                continue
            setattr(record, key, value)
        return True


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def current_request_id() -> str | None:
    """The current request's correlation id, or ``None`` outside a request."""
    if not has_request_context():
        return None
    return g.get(_REQUEST_ID_KEY)


def new_request_id() -> str:
    """A fresh correlation id. Twelve hex chars: short enough that a user
    can read one out of a browser over a call, wide enough (48 bits) that
    collisions inside a log retention window are not a concern."""
    return uuid.uuid4().hex[:12]


def log_context(**fields: Any) -> None:
    """Merge ``fields`` into the current request's ambient log context.

    Every log record emitted for the rest of the request carries them as
    top-level JSON fields. Call it at handler entry with whatever is known
    (datastack, mat_version, root_id, user id); call it again later to add
    what only becomes known mid-request. No-op outside a request context
    so service-layer code can call it unconditionally.
    """
    if not has_request_context():
        return
    context = g.get(_LOG_CONTEXT_KEY)
    if context is None:
        context = {}
        setattr(g, _LOG_CONTEXT_KEY, context)
    context.update({k: v for k, v in fields.items() if v is not None})


def get_log_context() -> dict:
    """The current request's ambient log context (empty dict outside one)."""
    if not has_request_context():
        return {}
    return dict(g.get(_LOG_CONTEXT_KEY) or {})


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def _extract_request_id(header_names: Iterable[str]) -> str:
    """First present header wins, else a generated id.

    ``X-Cloud-Trace-Context`` is special-cased: GCLB sends
    ``TRACE_ID/SPAN_ID;o=1`` and only the trace id is the stable
    correlator.
    """
    for name in header_names:
        raw = request.headers.get(name)
        if not raw:
            continue
        value = raw.strip()
        if name.lower() == "x-cloud-trace-context":
            value = value.split("/", 1)[0].strip()
        if value:
            # Bound the length: the id is echoed into response headers and
            # error bodies, and a caller-supplied header is untrusted input.
            return value[:64]
    return new_request_id()


def _install_json_logging(service_name: str) -> None:
    """Install the JSON formatter + context filter on the root logger, once.

    Idempotent in both directions: a second call is a no-op, and a host
    that already installed its own JSON handler (stamped with the marker
    attribute) keeps it — we only add the context filter so its records
    still carry ``request_id``.
    """
    root = logging.getLogger()
    context_filter = RequestContextFilter(service=service_name)

    existing = [h for h in root.handlers if getattr(h, _JSON_HANDLER_MARKER, False)]
    if not existing:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter(service=service_name))
        setattr(handler, _JSON_HANDLER_MARKER, True)
        # Drop a plain `logging.basicConfig()` stream handler rather than
        # logging every line twice, once structured and once not. The test
        # is `type(...) is StreamHandler` and not `isinstance`: pytest's
        # capture handler and most host handlers are *subclasses*, and
        # tearing those out would silently break log capture in whatever
        # process embedded this.
        for existing_handler in list(root.handlers):
            if type(existing_handler) is logging.StreamHandler:
                root.removeHandler(existing_handler)
        root.addHandler(handler)
        existing = [handler]

    for handler in existing:
        if not any(isinstance(f, RequestContextFilter) for f in handler.filters):
            handler.addFilter(context_filter)

    root.setLevel(logging.INFO)

    # Route `warnings.warn` through logging instead of letting it write
    # straight to stderr. Otherwise a warning lands in the middle of the
    # JSON stream as raw, multi-line, unparseable text — the source line
    # plus the echoed statement — which breaks structured log ingestion for
    # that record. Notably google.auth emits one per client construction,
    # and any pandas FutureWarning would do the same in production. Routed
    # here, they arrive as ordinary WARNING records on `py.warnings` and
    # pick up the JSON formatter and request context like anything else.
    logging.captureWarnings(True)


def init_observability(
    app,
    *,
    service_name: str,
    header_names: tuple[str, ...] = ("X-Request-Id", "X-Cloud-Trace-Context"),
) -> None:
    """Wire request ids + JSON logging into ``app``.

    Call this first in the app factory. Registering the ``before_request``
    hook before any other means every later hook — timing, request-state
    pinning — already sees ``g.request_id``.
    """
    _install_json_logging(service_name)

    @app.before_request
    def _assign_request_id():  # noqa: ANN202
        g.request_id = _extract_request_id(header_names)
        g.log_context = {}

    @app.after_request
    def _echo_request_id(response):  # noqa: ANN202
        request_id = g.get(_REQUEST_ID_KEY)
        if request_id:
            response.headers["X-Request-Id"] = request_id
        return response
