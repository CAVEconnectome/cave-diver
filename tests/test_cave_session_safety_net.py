"""CAVE transport safety net.

Not a per-call budget — a slow-but-alive CAVE is the downstream
service's problem. This covers the case a request timeout genuinely
must handle: a host that accepts nothing and answers nothing, where
`requests`' default (`timeout=None`) parks a gunicorn thread forever.
caveclient never passes `timeout=`, so the default has to be installed
on the sessions it builds for us.
"""

from __future__ import annotations

import caveclient.base as cc_base
import caveclient.session_config as cc_session_config
import requests

from cave_data_viewer.api import cave


def test_session_gets_a_default_timeout():
    session = requests.Session()
    seen: dict = {}
    session.request = lambda method, url, **kwargs: seen.update(kwargs) or "ok"

    cave._wrap_session_timeout(session, 3.0, 30.0)
    session.request("GET", "https://cave.example/x")

    assert seen["timeout"] == (3.0, 30.0)


def test_an_explicit_timeout_wins():
    session = requests.Session()
    seen: dict = {}
    session.request = lambda method, url, **kwargs: seen.update(kwargs) or "ok"

    cave._wrap_session_timeout(session, 3.0, 30.0)
    session.request("GET", "https://cave.example/x", timeout=1.5)

    assert seen["timeout"] == 1.5


def test_wrapping_is_idempotent():
    """Sessions can be handed to the wrapper more than once (the global
    hook plus the per-build sweep); stacking wrappers would be harmless
    but wasteful, and the guard makes it observable."""
    session = requests.Session()
    session.request = lambda method, url, **kwargs: kwargs

    cave._wrap_session_timeout(session, 3.0, 30.0)
    first = session.request
    cave._wrap_session_timeout(session, 99.0, 99.0)

    assert session.request is first
    assert session.request("GET", "u")["timeout"] == (3.0, 30.0)


def test_caveclient_session_factory_is_patched():
    """The hook has to be in place on BOTH module objects: `caveclient.base`
    did `from .session_config import _patch_session`, so patching only
    `session_config` would leave the name it actually calls untouched —
    and every lazily-built sub-client session unbounded."""
    assert getattr(cc_session_config._patch_session, "_cdv_wrapped", False)
    assert cc_base._patch_session is cc_session_config._patch_session


def test_patched_factory_installs_the_timeout():
    session = requests.Session()
    seen: dict = {}
    session.request = lambda method, url, **kwargs: seen.update(kwargs) or "ok"

    cc_base._patch_session(session)
    session.request("GET", "https://cave.example/x")

    assert seen["timeout"] == (
        cave.DEFAULT_CONNECT_TIMEOUT,
        cave.DEFAULT_READ_TIMEOUT,
    )


def test_retries_are_bounded():
    """caveclient defaults to 4 attempts per request per thread with a
    502/503/504 force-list — a pile-on against a CAVE that is already
    struggling."""
    assert cc_session_config.get_session_defaults()["max_retries"] == 1


def test_apply_session_timeouts_does_not_construct_sub_clients():
    """Reading `client.materialize` builds a sub-client and issues a
    version probe, so the sweep must only look at already-realised
    attributes."""

    class _Exploding:
        session = None

        @property
        def materialize(self):
            raise AssertionError("sub-client was eagerly constructed")

    client = _Exploding()
    client.__dict__["_info"] = type("Sub", (), {"session": requests.Session()})()
    cave._apply_session_timeouts(client, 3.0, 30.0)

    assert client.__dict__["_info"].session._cdv_timeout_installed is True
