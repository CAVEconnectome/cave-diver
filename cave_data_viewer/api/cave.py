"""CAVEclient construction with explicit auth-handling.

Two named functions force every call site to declare whether anonymous fallback
to `~/.cloudvolume/secrets/cave-secret.json` is intentional. The single
`make_client(auth_token=None)` ergonomic from earlier was unsafe: a missing
middle-auth token would silently elevate to whatever cave-secret holds (often a
service account in production). All anonymous calls log a reason for audit.
"""

import logging
import os
from urllib.parse import urlparse

import caveclient.session_config as _cc_session_config
from caveclient import CAVEclient
from caveclient.tools.caching import CachedClient

logger = logging.getLogger("cdv.cave")
audit_logger = logging.getLogger("cdv.audit")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("ignoring non-numeric %s=%r; using %s", name, raw, default)
        return default


# Safety-net timeouts, NOT per-call budgets. A slow-but-alive CAVE is the
# downstream service's problem to bound; what we must never do is park a
# gunicorn thread forever on a host that black-holes packets. Connect is
# tight (a reachable host answers the handshake in well under a second);
# read is deliberately generous because a cold synapse query on a
# heavily-connected neuron legitimately runs into the minutes.
DEFAULT_CONNECT_TIMEOUT = _env_float("CDV_CAVE_CONNECT_TIMEOUT_SECONDS", 10.0)
DEFAULT_READ_TIMEOUT = _env_float("CDV_CAVE_READ_TIMEOUT_SECONDS", 300.0)

# caveclient's own default is `max_retries=3` with a 502/503/504
# force-list, i.e. four attempts per request per thread. Against a
# degraded CAVE that multiplies our load on an already-struggling
# service and stretches every failing request out by the backoff sum.
# One retry keeps the "transient blip" recovery and drops the pile-on.
# Called at import so it lands before any client is constructed
# (`set_session_defaults` only affects clients created after the call).
_cc_session_config.set_session_defaults(max_retries=1)


def _wrap_session_timeout(session, connect_timeout: float, read_timeout: float) -> None:
    """Give `session.request` a default `timeout` when the caller omits one.

    caveclient never passes `timeout=`, and `requests` defaults to
    None = wait forever. Wrapping the bound method (rather than
    subclassing `Session`) is the only hook that survives caveclient
    constructing its own sessions internally.
    """
    if getattr(session, "_cdv_timeout_installed", False):
        return
    original_request = session.request

    def request(method, url, *args, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (connect_timeout, read_timeout)
        return original_request(method, url, *args, **kwargs)

    session.request = request
    session._cdv_timeout_installed = True


def _install_global_session_timeout() -> None:
    """Patch caveclient's session factory hook so EVERY sub-client session
    gets the default timeout.

    Sub-clients (`client.materialize`, `client.chunkedgraph`, …) are
    lazily constructed on first property access, each with its own
    `requests.Session`. Walking them at build time would force-construct
    all of them (each `ClientBase.__init__` issues a version probe), so
    we hook the one function they all call instead:
    `caveclient.base.ClientBase.__init__` invokes
    `session_config._patch_session(self.session, ...)` immediately after
    creating the session and before its first request.
    """
    original = getattr(_cc_session_config, "_patch_session", None)
    if original is None or getattr(original, "_cdv_wrapped", False):
        return

    def _patch_session(session, *args, **kwargs):
        result = original(session, *args, **kwargs)
        try:
            _wrap_session_timeout(session, DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT)
        except Exception:  # pragma: no cover - never break client construction
            logger.exception("failed to install default CAVE session timeout")
        return result

    _patch_session._cdv_wrapped = True
    _cc_session_config._patch_session = _patch_session
    # `caveclient.base` did `from .session_config import _patch_session`, so
    # the name it actually calls has to be rebound too.
    try:
        import caveclient.base as _cc_base

        _cc_base._patch_session = _patch_session
    except Exception:  # pragma: no cover
        logger.exception("failed to patch caveclient.base._patch_session")


_install_global_session_timeout()


def _ensure_scheme(server_address: str) -> str:
    if not urlparse(server_address).scheme:
        return f"https://{server_address}"
    return server_address


def _apply_session_timeouts(client, connect_timeout: float, read_timeout: float) -> None:
    """Belt-and-braces pass over sub-clients that already exist.

    The global `_patch_session` hook above covers construction; this
    catches any session built before this module was imported (or by a
    caveclient version whose internals moved). Only inspects `__dict__`
    — reading properties here would eagerly build every sub-client.
    """
    candidates = [client, *vars(client).values()]
    for obj in candidates:
        session = getattr(obj, "session", None)
        if session is None or not hasattr(session, "request"):
            continue
        try:
            _wrap_session_timeout(session, connect_timeout, read_timeout)
        except Exception:  # pragma: no cover
            logger.exception("failed to install default CAVE session timeout")


def _build(
    datastack_name,
    server_address,
    auth_token,
    materialize_version,
    *,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
):
    client = CachedClient(
        datastack_name=datastack_name,
        server_address=_ensure_scheme(server_address),
        auth_token=auth_token,
    )
    _apply_session_timeouts(
        client,
        DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else float(connect_timeout),
        DEFAULT_READ_TIMEOUT if read_timeout is None else float(read_timeout),
    )
    if materialize_version not in (None, "live", ""):
        client.materialize.version = int(materialize_version)
    return client


def make_client_with_token(
    datastack_name: str,
    server_address: str,
    auth_token: str,
    materialize_version: int | str | None = None,
    *,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
) -> CAVEclient:
    """Build a CAVEclient with an explicit non-empty token. Raises if missing."""
    if not auth_token or not isinstance(auth_token, str):
        raise ValueError(
            f"make_client_with_token requires a non-empty string auth_token; "
            f"got {type(auth_token).__name__}. Use make_client_anonymous() if "
            f"local cave-secret fallback is intentional."
        )
    return _build(
        datastack_name,
        server_address,
        auth_token,
        materialize_version,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )


def make_client_anonymous(
    datastack_name: str,
    server_address: str,
    materialize_version: int | str | None = None,
    *,
    reason: str,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
) -> CAVEclient:
    """Build a CAVEclient backed by the local cave-secret fallback.

    **Dev bypass only.** In a deployment
    `~/.cloudvolume/secrets/cave-secret.json` is a mounted service-account
    credential, so every call here runs as that account rather than as the
    requesting user — there is no production code path that should want
    that. `reason` is mandatory and logged at WARNING on the `cdv.audit`
    logger precisely so an unexpected production call is visible in the
    log stream rather than silent.
    """
    audit_logger.warning(
        "anonymous_cave_client reason=%s datastack=%s token_source=cave-secret",
        reason,
        datastack_name,
    )
    return _build(
        datastack_name,
        server_address,
        None,
        materialize_version,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )


def make_global_client_with_token(server_address: str, auth_token: str) -> CAVEclient:
    if not auth_token or not isinstance(auth_token, str):
        raise ValueError("make_global_client_with_token requires a non-empty string auth_token")
    return CAVEclient(
        datastack_name=None,
        server_address=_ensure_scheme(server_address),
        global_only=True,
        auth_token=auth_token,
    )


def request_client(
    datastack_name: str,
    server_address: str,
    *,
    auth_token: str | None,
    dev_bypass: bool,
    materialize_version: int | str | None = None,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
) -> CAVEclient:
    """Per-request CAVEclient builder. The single sanctioned dispatch from
    request handlers — refuses to fall back to cave-secret unless dev bypass
    is explicitly on. Production middle-auth misconfigurations surface as a
    raised error rather than silent privilege escalation.
    """
    if auth_token:
        return make_client_with_token(
            datastack_name, server_address, auth_token,
            materialize_version=materialize_version,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )
    if dev_bypass:
        return make_client_anonymous(
            datastack_name, server_address,
            materialize_version=materialize_version,
            reason="dev_bypass",
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )
    raise ValueError(
        "request_client called without an auth token outside of dev bypass. "
        "Refusing to fall back to ~/.cloudvolume/secrets/cave-secret.json — "
        "this would silently use whatever token lives there. Investigate why "
        "middle_auth_client did not populate flask.g.auth_token."
    )
