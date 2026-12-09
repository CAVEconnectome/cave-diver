"""Upstream-outage classification.

The point of `classify_upstream_error` is that "CAVE/GCS is down" is a
distinct, structured state the SPA can render differently from "your
request was wrong". These tests pin each mapping, the wrapped-exception
walk, and — most importantly — the negative cases: a 4xx from CAVE and
an ordinary bug must NOT be reported as an outage.
"""

from __future__ import annotations

import pytest
import requests
import urllib3.exceptions

from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services import upstream
from cave_data_viewer.api.services.blob_store import BlobStoreError
from cave_data_viewer.api.services.upstream import (
    classify_upstream_error,
    raise_upstream_or_502,
)


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} Server Error", response=response)


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.ConnectionError("refused"),
        requests.exceptions.Timeout("timed out"),
        requests.exceptions.ConnectTimeout("connect timed out"),
        requests.exceptions.ReadTimeout("read timed out"),
        urllib3.exceptions.MaxRetryError(pool=None, url="https://cave", reason=None),
        urllib3.exceptions.NewConnectionError(None, "no route"),
        _http_error(502),
        _http_error(503),
        _http_error(504),
        _http_error(500),
    ],
)
def test_cave_transport_failures_classify_as_upstream_unavailable(exc):
    err = classify_upstream_error(exc)
    assert isinstance(err, ApiError)
    assert err.status == 503
    assert err.code == "upstream_unavailable"
    assert err.details["service"] == "cave"
    assert err.details["reason"] == type(exc).__name__
    assert err.hint


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_cave_4xx_is_not_an_outage(status):
    """A 404 for a missing table is a request problem, not an outage —
    it must keep the 502 relay path rather than claiming CAVE is down."""
    assert classify_upstream_error(_http_error(status)) is None


def test_unrelated_exceptions_return_none():
    assert classify_upstream_error(ValueError("bad column")) is None
    assert classify_upstream_error(KeyError("missing")) is None


@pytest.mark.parametrize(
    "name",
    [
        "ServiceUnavailable",
        "DeadlineExceeded",
        "RetryError",
        "GatewayTimeout",
        "InternalServerError",
    ],
)
def test_google_api_core_failures_classify_as_gcs(name):
    from google.api_core import exceptions as gexc

    cls = getattr(gexc, name)
    try:
        exc = cls("boom")
    except TypeError:  # RetryError takes (message, cause)
        exc = cls("boom", ValueError("cause"))
    err = classify_upstream_error(exc)
    assert err is not None
    assert err.details["service"] == "gcs"
    assert err.details["reason"] == name


def test_google_auth_transport_error_classifies_as_gcs():
    from google.auth.exceptions import TransportError

    err = classify_upstream_error(TransportError("no metadata server"))
    assert err is not None
    assert err.details["service"] == "gcs"


def test_wrapped_cause_is_walked():
    """`BlobStoreError` wraps the SDK exception via `raise ... from exc`;
    the classifier has to look through the wrapper."""
    try:
        try:
            raise requests.exceptions.ConnectionError("refused")
        except Exception as inner:
            raise BlobStoreError("Unable to read gs://bucket/key") from inner
    except BlobStoreError as outer:
        err = classify_upstream_error(outer)

    assert err is not None
    # Even though the matching link is a `requests` exception, the chain
    # came out of the blob store — that's a storage outage, not a CAVE one.
    assert err.details["service"] == "gcs"


def test_implicit_context_is_walked():
    try:
        try:
            raise requests.exceptions.Timeout("timed out")
        except Exception:
            raise RuntimeError("refresh failed")
    except RuntimeError as outer:
        err = classify_upstream_error(outer)
    assert err is not None
    assert err.details["service"] == "cave"


def test_self_referential_chain_terminates():
    exc = ValueError("loop")
    exc.__context__ = exc
    assert classify_upstream_error(exc) is None


def test_classifier_never_raises(monkeypatch):
    monkeypatch.setattr(
        upstream, "_exception_chain", lambda exc, **_: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert classify_upstream_error(ValueError("x")) is None


def test_raise_upstream_or_502_prefers_the_503(caplog):
    with pytest.raises(ApiError) as caught:
        raise_upstream_or_502(
            requests.exceptions.ConnectionError("refused"),
            "cave_upstream",
            "CAVE request failed",
        )
    assert caught.value.status == 503
    assert caught.value.code == "upstream_unavailable"


def test_raise_upstream_or_502_sanitises_and_logs(caplog, monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: False)
    with caplog.at_level("ERROR"):
        with pytest.raises(ApiError) as caught:
            raise_upstream_or_502(
                ValueError("internal-host.example:5432 refused"),
                "cave_upstream",
                "CAVE request failed",
            )
    err = caught.value
    assert err.status == 502
    assert err.message == "CAVE request failed"
    assert err.details["reason"] == "ValueError"
    assert err.details["request_id"]
    # The raw text must not reach the client, but must reach the log,
    # joined to the client's request id.
    assert "internal-host" not in str(err.details)
    assert any(
        getattr(r, "request_id", None) == err.details["request_id"]
        for r in caplog.records
    )
    assert any("internal-host" in r.exc_text for r in caplog.records if r.exc_text)


def test_raise_upstream_or_502_echoes_raw_text_under_dev_bypass(monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: True)
    with pytest.raises(ApiError) as caught:
        raise_upstream_or_502(
            ValueError("internal-host.example:5432 refused"),
            "cave_upstream",
            "CAVE request failed",
        )
    assert "internal-host" in caught.value.details["error"]


def test_raise_upstream_or_502_honours_status_override(monkeypatch):
    monkeypatch.setattr(upstream, "is_dev_bypass", lambda: False)
    with pytest.raises(ApiError) as caught:
        raise_upstream_or_502(
            ValueError("x"), "recipe_storage_failed", "storage failed", status=500
        )
    assert caught.value.status == 500
