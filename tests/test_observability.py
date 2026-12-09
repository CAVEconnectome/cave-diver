"""Request ids and the JSON log formatter.

The module is written to be lifted into other CAVE services unchanged, so
these tests exercise it through a bare Flask app rather than through
`create_app` — anything that only works because of cave-diver wiring is a
bug in the module.
"""

from __future__ import annotations

import json
import logging

import pytest
from flask import Flask, g

from cave_data_viewer.api.services.observability import (
    JsonFormatter,
    current_request_id,
    get_log_context,
    init_observability,
    log_context,
)


@pytest.fixture()
def obs_app():
    app = Flask(__name__)
    init_observability(app, service_name="test-service")

    @app.route("/ping")
    def _ping():
        log_context(datastack="minnie65_public", mat_version=1300)
        logging.getLogger("cdv.test").info("hello", extra={"custom": 7})
        return {"request_id": current_request_id()}

    return app


def test_generated_request_id_is_echoed_on_the_response(obs_app):
    resp = obs_app.test_client().get("/ping")
    assert resp.headers["X-Request-Id"] == resp.get_json()["request_id"]
    assert len(resp.headers["X-Request-Id"]) == 12


def test_caller_supplied_request_id_wins(obs_app):
    resp = obs_app.test_client().get("/ping", headers={"X-Request-Id": "abc-123"})
    assert resp.headers["X-Request-Id"] == "abc-123"


def test_cloud_trace_header_contributes_only_the_trace_id(obs_app):
    """GCLB sends `TRACE_ID/SPAN_ID;o=1`; only the trace id correlates."""
    resp = obs_app.test_client().get(
        "/ping", headers={"X-Cloud-Trace-Context": "deadbeef1234/99;o=1"}
    )
    assert resp.headers["X-Request-Id"] == "deadbeef1234"


def test_first_present_header_wins_over_later_ones(obs_app):
    resp = obs_app.test_client().get(
        "/ping",
        headers={"X-Request-Id": "explicit", "X-Cloud-Trace-Context": "trace/1"},
    )
    assert resp.headers["X-Request-Id"] == "explicit"


def test_caller_supplied_id_is_length_bounded(obs_app):
    """The header is untrusted input and is echoed straight back."""
    resp = obs_app.test_client().get("/ping", headers={"X-Request-Id": "x" * 500})
    assert len(resp.headers["X-Request-Id"]) == 64


def test_records_carry_the_request_id_service_and_log_context(obs_app, caplog):
    with caplog.at_level(logging.INFO):
        resp = obs_app.test_client().get("/ping")
    record = next(r for r in caplog.records if r.name == "cdv.test")

    assert record.request_id == resp.headers["X-Request-Id"]
    # `service` is whichever name installed the root handler first — the
    # root logger is process-wide, so it is one name per process, not per
    # app. Assert only that it is populated.
    assert record.service
    assert record.datastack == "minnie65_public"
    assert record.mat_version == 1300
    assert record.custom == 7


def test_log_context_and_request_id_are_noops_outside_a_request():
    log_context(datastack="whatever")  # must not raise
    assert get_log_context() == {}
    assert current_request_id() is None


def test_log_context_drops_none_values(obs_app):
    with obs_app.test_request_context("/ping"):
        obs_app.preprocess_request()
        log_context(datastack="ds", mat_version=None, live=True)
        assert get_log_context() == {"datastack": "ds", "live": True}


def test_log_context_cannot_shadow_intrinsic_record_fields(obs_app, caplog):
    """A context key colliding with `msg` / `name` would corrupt the record
    for every other handler in the process."""

    @obs_app.route("/collide")
    def _collide():
        log_context(msg="hijacked", name="hijacked")
        logging.getLogger("cdv.collide").info("intact")
        return {}

    with caplog.at_level(logging.INFO):
        obs_app.test_client().get("/collide")
    record = next(r for r in caplog.records if r.name == "cdv.collide")
    assert record.getMessage() == "intact"


def _format(record) -> dict:
    return json.loads(JsonFormatter(service="svc").format(record))


def test_formatter_emits_cloud_logging_severity_and_iso_time():
    record = logging.LogRecord(
        "cdv.x", logging.WARNING, __file__, 1, "careful", (), None
    )
    payload = _format(record)
    assert payload["severity"] == "WARNING"
    assert payload["time"].endswith("+00:00")
    assert payload["logger"] == "cdv.x"
    assert payload["message"] == "careful"
    assert payload["service"] == "svc"


def test_formatter_renders_extras_and_nested_dicts():
    record = logging.LogRecord("cdv.x", logging.INFO, __file__, 1, "t", (), None)
    record.stages = {"synapse_query": [12.0, 9.5]}
    assert _format(record)["stages"] == {"synapse_query": [12.0, 9.5]}


def test_formatter_renders_exceptions_under_exception_key():
    try:
        raise ValueError("kaboom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "cdv.x", logging.ERROR, __file__, 1, "bad", (), sys.exc_info()
        )
    payload = _format(record)
    assert "ValueError: kaboom" in payload["exception"]


def test_formatter_is_tolerant_of_unserialisable_extras():
    record = logging.LogRecord("cdv.x", logging.INFO, __file__, 1, "t", (), None)
    record.blob = object()
    assert isinstance(_format(record)["blob"], str)


def test_installing_twice_does_not_duplicate_handlers():
    root = logging.getLogger()
    before = len(root.handlers)
    init_observability(Flask(__name__), service_name="a")
    init_observability(Flask(__name__), service_name="b")
    assert len(root.handlers) == before


def test_pytest_capture_handlers_survive_installation(caplog):
    """`caplog` (and any host's capture handler) is a StreamHandler
    *subclass*; tearing those out would silently break log capture in
    whatever process embedded this module."""
    with caplog.at_level(logging.INFO):
        init_observability(Flask(__name__), service_name="c")
        logging.getLogger("cdv.after_install").info("still captured")
    assert any(r.name == "cdv.after_install" for r in caplog.records)


def test_timing_line_carries_the_request_id_and_context(caplog):
    """The `request_timing` record's fields must be top-level attributes
    (so they render as top-level JSON keys), joined to the request id."""
    from cave_data_viewer.api.services.timing import init_timing

    app = Flask(__name__)
    init_observability(app, service_name="test-service")
    init_timing(app)

    @app.route("/timed")
    def _timed():
        log_context(datastack="minnie65_public", ticket_minted=True)
        return {}

    with caplog.at_level(logging.INFO):
        resp = app.test_client().get("/timed")

    record = next(r for r in caplog.records if r.name == "cdv.timing")
    assert record.getMessage() == "request_timing"
    assert record.request_id == resp.headers["X-Request-Id"]
    assert record.endpoint == "/timed"
    assert record.datastack == "minnie65_public"
    assert record.ticket_minted is True
    assert isinstance(record.stages, dict)
    assert "stages" in json.loads(JsonFormatter(service="svc").format(record))


def test_request_id_is_available_to_later_before_request_hooks():
    """`init_observability` must register its hook first so anything else
    on the request lifecycle can already see the id."""
    app = Flask(__name__)
    init_observability(app, service_name="test-service")
    seen: list[str | None] = []

    @app.before_request
    def _later():
        seen.append(g.get("request_id"))

    @app.route("/x")
    def _x():
        return {}

    app.test_client().get("/x")
    assert seen and seen[0]


def test_init_enables_warning_capture(obs_app):
    """`warnings.warn` must not bypass the JSON stream.

    Uncaptured, a warning goes straight to stderr as raw multi-line text
    (source line + echoed statement) interleaved with the JSON records,
    which breaks structured ingestion for whatever parses the stream.
    google.auth emits one per client construction, so this is not
    hypothetical.

    Asserted via logging's capture flag rather than by calling
    `warnings.warn`: pytest's own warnings plugin swaps `showwarning` for
    the duration of each test, so an end-to-end warn/observe here would be
    testing the plugin, not us. `_warnings_showwarning` is non-None exactly
    while `captureWarnings(True)` is in effect.
    """
    assert logging._warnings_showwarning is not None


def test_a_captured_warning_renders_as_one_json_line(obs_app):
    """A `py.warnings` record must survive the formatter intact — warnings
    are multi-line by nature, and a raw newline would split one event across
    two log lines."""
    formatter = JsonFormatter(service="test-service")
    record = logging.LogRecord(
        name="py.warnings",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="%s:113: UserWarning: quota project missing\n  warnings.warn(_MSG)",
        args=(),
        exc_info=None,
    )
    rendered = formatter.format(record)
    assert "\n" not in rendered
    payload = json.loads(rendered)
    assert payload["severity"] == "WARNING"
    assert "quota project missing" in payload["message"]
