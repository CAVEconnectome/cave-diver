"""CAVEclient construction with explicit auth-handling.

Two named functions force every call site to declare whether anonymous fallback
to `~/.cloudvolume/secrets/cave-secret.json` is intentional. The single
`make_client(auth_token=None)` ergonomic from earlier was unsafe: a missing
middle-auth token would silently elevate to whatever cave-secret holds (often a
service account in production). All anonymous calls log a reason for audit.
"""

import logging
import os
import threading
import time
from urllib.parse import urlparse

import caveclient.session_config as _cc_session_config
from caveclient import CAVEclient, servermeta

from .services.timing import timer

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


# --- Optional HTTP tracing --------------------------------------------------
#
# Set `CDV_CAVE_TRACE_HTTP=1` to log one line per outbound HTTP request made
# by caveclient (method, URL, wall time), tagged with the request id. Off by
# default — it is a diagnostic for "where is client construction spending
# its time", which is otherwise near-impossible to answer: the calls happen
# deep inside caveclient's lazily-constructed sub-clients, several layers
# below anything this service calls directly.
#
# Patched at `Session.send` rather than `Session.request` so it also catches
# the bare `requests.get` calls caveclient makes outside any session.
_TRACE_HTTP = os.environ.get("CDV_CAVE_TRACE_HTTP", "").strip().lower() in (
    "1",
    "true",
    "yes",
)

http_logger = logging.getLogger("cdv.cave.http")


def _install_http_trace() -> None:
    if not _TRACE_HTTP:
        return
    import requests.sessions

    original = requests.sessions.Session.send
    if getattr(original, "_cdv_traced", False):
        return

    def send(self, request, **kwargs):
        started = time.perf_counter()
        try:
            return original(self, request, **kwargs)
        finally:
            http_logger.info(
                "cave_http %s %s %.1fms",
                request.method,
                request.url,
                (time.perf_counter() - started) * 1000,
            )

    send._cdv_traced = True
    requests.sessions.Session.send = send


try:
    _install_http_trace()
except Exception:  # pragma: no cover - never break import
    logger.exception("failed to install CAVE HTTP tracing")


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


# --- Server-metadata caching ------------------------------------------------
#
# Building a CAVEclient is per-request, and the lookups it performs — the
# info-service payload, each service's API and software versions, the
# materialization version list — describe the *deployment*, not the caller.
# caveclient caches them process-wide when asked; without it, warm client
# construction cost ~980ms per request, essentially all of it re-fetching
# answers the pod already had.
#
# Caching is opt-in upstream and stays off unless configured here, so
# scripts and unit tests that import this module get unchanged behaviour.
#
# Entries are shared across auth tokens: any user who can reach a datastack
# sees the same metadata. That is safe because every datastack route checks
# the caller's `view` permission first (`auth.datastack_view_required`). Set
# `CDV_CAVE_TOKEN_SCOPED_INFO=1` to key the info payload per token instead,
# for a deployment where tokens in one process have genuinely different
# permissions on the same datastack.
def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def configure_server_metadata_cache() -> dict:
    """Turn on caveclient's server-metadata cache. Call once at startup.

    Returns the configuration applied, for the startup log.

    Upstream simplified this surface: what used to be a per-category TTL map
    is now two buckets, and the tuning knobs collapsed to four.

    - **Per-category TTLs became `ttl_slow` / `ttl_fast`.** Only the
      materialization *version list* and the per-version metadata listing
      are fast-changing; API versions, service
      versions, the info payload and table metadata all share `ttl_slow`.
      The defaults below keep this service no *staler* than its previous
      settings allowed: `ttl_slow` takes the shortest of the old slow group
      (info and server version, both 1h) rather than the longest.
    - **The metadata timeout is no longer configurable**, but it is still
      enforced — `servermeta.METADATA_TIMEOUT` is 30s, the same bound this
      service used to set. Nothing was lost, only the knob.
    - **`eager_server_version` is gone**; lookups are lazy, which is what
      this service already asked for.
    - **Table and version metadata are now cached unconditionally**
      (`servermeta.ALWAYS_ON`), independent of this switch, as they were
      before the cache existed.

    On the authorization warning upstream attaches to enabling this: with
    caching on, a caller whose token lacks access to a datastack can still
    read the cached info payload. That is safe here because every datastack
    route is gated by `@datastack_view_required` — a middle-auth `view`
    permission check on the datastack, not merely authentication — *before*
    a client is built, which is the "service endpoint guarded by an
    authorization decorator" case upstream describes. Bare `@auth_required`
    would NOT satisfy it: it proves the token maps to a user, not that the
    user may read this datastack. Data requests still carry the caller's
    own token.
    """
    # Env vars that no longer have an upstream knob to drive. Reported
    # rather than silently ignored so a deployment still setting one can
    # see that from `startup_summary`.
    ignored = [
        name
        for name in (
            "CDV_CAVE_API_VERSIONS_CACHE_TTL_SECONDS",
            "CDV_CAVE_SERVER_VERSION_CACHE_TTL_SECONDS",
            "CDV_CAVE_INFO_CACHE_TTL_SECONDS",
            "CDV_CAVE_MAT_VERSION_METADATA_TTL_SECONDS",
            # Still enforced upstream at METADATA_TIMEOUT, just not tunable.
            "CDV_CAVE_METADATA_TIMEOUT_SECONDS",
            # Renamed: token scoping now covers every datastack-scoped
            # entry, not just the info payload.
            "CDV_CAVE_TOKEN_SCOPED_INFO",
        )
        if os.environ.get(name) is not None
    ]

    if not _env_bool("CDV_CAVE_METADATA_CACHE", True):
        servermeta.disable_server_cache()
        logger.info("CAVE server-metadata cache disabled by CDV_CAVE_METADATA_CACHE")
        return {"enabled": False, "ignored_env": ignored}

    applied = {
        "enabled": True,
        # Slow-changing: API versions, service versions, info payload,
        # table + version metadata.
        "ttl_slow": _env_float("CDV_CAVE_SLOW_CACHE_TTL_SECONDS", 3_600.0),
        # Fast-changing: the materialization version list and its
        # per-version metadata listing. Short so a new
        # materialization becomes visible promptly; a miss is one cheap
        # call, and `_pin_mat_version` covers the window anyway.
        "ttl_fast": _env_float("CDV_CAVE_VERSIONS_CACHE_TTL_SECONDS", 300.0),
        # Keys EVERY datastack-scoped entry by token, not just the info
        # payload — hence the rename from CDV_CAVE_TOKEN_SCOPED_INFO. Only
        # needed where tokens in one process have genuinely different
        # permissions on the same datastack.
        "token_scoped": _env_bool("CDV_CAVE_TOKEN_SCOPED", False),
        "maxsize": int(_env_float("CDV_CAVE_METADATA_CACHE_MAXSIZE", 512.0)),
        # Not ours to set any more; surfaced so the effective bound is
        # visible in `startup_summary` rather than implicit.
        "metadata_timeout": servermeta.METADATA_TIMEOUT,
    }
    servermeta.enable_server_cache(
        ttl_slow=applied["ttl_slow"],
        ttl_fast=applied["ttl_fast"],
        token_scoped=applied["token_scoped"],
        maxsize=applied["maxsize"],
    )
    if ignored:
        logger.warning(
            "cave_metadata_cache_env_ignored", extra={"ignored_env": ignored}
        )
    return {**applied, "ignored_env": ignored}


def server_metadata_cache_stats() -> dict:
    """Cache counters for `/stats`.

    Upstream's simplification removed the counter registry, so there are no
    hit/miss counts to report. Returning an explicit
    `counters_available: False` rather than a dict of zeros is deliberate:
    zeros that can never increment look like a stone-cold cache and would
    quietly mislead whatever is graphing this. The `enabled` flag is still
    worth reporting — it answers "is caching even on in this pod?", which
    is the question `/stats` was mainly being read for.
    """
    return {
        "counters_available": False,
        "enabled": bool(servermeta._settings.get("enabled")),
    }


def refresh_client_caches(server_address: str | None = None) -> int:
    """Drop cached CAVE metadata so the next client build is cold.

    The escape hatch for stale metadata: when a request fails in a way that
    suggests the cached description of the deployment is out of date — an
    unknown table, a rejected version, a 404 from an endpoint that should
    exist — drop it and retry rather than serving the error until a TTL
    expires.

    Scope is a **server address**, not a datastack. Upstream dropped
    per-datastack and per-category invalidation on the grounds that a cold
    rebuild costs one request per kind of metadata, so narrowing rarely
    pays. The practical consequence here: a stale-version retry for one
    datastack cold-starts every datastack served by that deployment. That
    is acceptable because the retry is rare (only a rejected version
    triggers it) and each refetch is a single cheap call — but it is
    coarser than before, so don't call this on a hot path.
    """
    removed = servermeta.invalidate_server_cache(server_address=server_address)
    logger.info(
        "invalidated %s CAVE metadata entries (server=%s)", removed, server_address
    )
    return removed


def _pin_mat_version(mat_client, datastack_name: str, version: int) -> None:
    """Pin the materialization version, refetching the version list once if
    the cached one turns out to be stale.

    `materialize.version = N` validates N against `get_versions`, which is
    served from the metadata cache. A version published — or expired —
    inside the TTL window would otherwise be rejected against a list that is
    merely out of date, so a rejection is treated as a staleness signal
    first and only reported as an error if it survives a cold lookup.

    Note the blast radius: upstream no longer invalidates a single category
    for a single datastack, so this drops the whole process's cached server
    metadata. Tolerable because the path is rare — it runs only when a
    version is actually rejected — and every dropped entry costs one cheap
    refetch. `ttl_fast` (300s here) keeps that rare in the first place.
    """
    try:
        mat_client.version = version
    except ValueError:
        servermeta.invalidate_server_cache()
        logger.info(
            "mat_version %s rejected against the cached version list for %s; "
            "dropped cached CAVE metadata and retrying once",
            version,
            datastack_name,
        )
        mat_client.version = version


def _build(
    datastack_name,
    server_address,
    auth_token,
    materialize_version,
    *,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
):
    # Timed here because this is the single construction point every request
    # path funnels through, and it is not free. Untimed, it was the largest
    # unattributed block in the service — ~1s of every request landing in
    # `processing_ms` as if it were in-process compute. The two inner
    # stages split that cost so it stays attributable: they deliberately do
    # NOT end in `_query`, so they don't double-count into `cave_ms` on top
    # of the enclosing `cave_client_init` (see services/timing.py).
    # `timer` is a no-op outside a request context, so direct-service and
    # unit-test call paths are unaffected.
    server_address = _ensure_scheme(server_address)
    with timer("cave_client_init"):
        with timer("cave_client_ctor"):
            client = CAVEclient(
                datastack_name=datastack_name,
                server_address=server_address,
                auth_token=auth_token,
                # We always pass an explicit server address, so caveclient's
                # datastack->server lookup file is never consulted on our
                # behalf. Leaving the write on has a server process
                # rewriting a shared on-disk map from request threads, and
                # emitting a WARNING about it, for a cache it never reads.
                write_server_cache=False,
            )
        _apply_session_timeouts(
            client,
            DEFAULT_CONNECT_TIMEOUT
            if connect_timeout is None
            else float(connect_timeout),
            DEFAULT_READ_TIMEOUT if read_timeout is None else float(read_timeout),
        )
        if materialize_version not in (None, "live", ""):
            with timer("cave_mat_version_set"):
                _pin_mat_version(
                    client.materialize, datastack_name, int(materialize_version)
                )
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
