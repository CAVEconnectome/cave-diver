import logging
import os
from functools import wraps

import flask

logger = logging.getLogger("cdv.auth")


_DEV_BYPASS = os.environ.get("CDV_DEV_AUTH_BYPASS", "").lower() in {"1", "true", "yes", "on"}


def _bypass_decorator(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)
    return wrapper


if _DEV_BYPASS:
    auth_required = _bypass_decorator
    auth_requires_permission = lambda *_, **__: _bypass_decorator  # noqa: E731
else:
    from middle_auth_client import (
        auth_required as auth_required,
        auth_requires_permission as auth_requires_permission,
    )


# --- Datastack permission ----------------------------------------------------
#
# `@auth_required` proves only that the token belongs to *some* user on the
# auth server. It says nothing about whether that user may read a given
# datastack. The materialization engine makes that second check on every
# request (`auth_requires_permission("view", table_arg="datastack_name")`),
# and this service used to lean on it — but a warm cache hit never reaches
# the materialization engine, so the check has to happen here, before any
# cached datastack content is served.
#
# The check below is the same one, run by the same middle-auth code: map the
# datastack to its auth dataset, require `view` on it. It is datastack-level
# because that is the only granularity CAVE permissions have — there is no
# per-table ACL to mirror. middle-auth caches both lookups (token → user,
# and (datastack, token) → dataset) for `TOKEN_CACHE_TTL` (300s), so a warm
# request makes no extra network call, and a revoked user loses access
# within the same window as on the materialization engine. No service
# credential is involved: with no `AUTH_TOKEN` configured the dataset lookup
# runs under the caller's own token.

DATASTACK_PERMISSION = "view"
DATASTACK_NAMESPACE = "datastack"

_permission_probe = None


def _get_permission_probe():
    """middle-auth's permission decorator wrapped around a no-op, so every
    caller — URL-kwarg routes, the poll route, the examples list — runs the
    identical upstream logic (stale-permission retry, terms-of-service
    handling) rather than a local reimplementation of it. Returns `None`
    when permitted, a `flask.Response` when not. Built lazily so dev-bypass
    processes never import the decorator."""
    global _permission_probe
    if _permission_probe is None:
        from middle_auth_client import auth_requires_permission as _mac_requires

        _permission_probe = _mac_requires(
            DATASTACK_PERMISSION,
            table_arg="ds",
            resource_namespace=DATASTACK_NAMESPACE,
        )(lambda ds: None)
    return _permission_probe


def require_datastack_view(ds: str | None):
    """Enforce `view` on `ds` for the current (already authenticated) request.

    Returns `None` when the caller may proceed. When they may not:

    - raises `ApiError` carrying middle-auth's own code (`missing_permission`,
      `missing_tos`, `invalid_table_id`) so the body has this service's
      error shape and a request id;
    - or returns a redirect `Response` — middle-auth sends a *browser*
      navigation that is missing terms-of-service straight to the accept
      form. Callers must return it as-is.

    Must run inside a route already wrapped by `@auth_required` (it relies on
    `flask.g.auth_token` / `auth_user` / `public_access`). Fails closed: an
    auth-server error propagates as a 5xx, never as access.
    """
    if _DEV_BYPASS:
        return None
    from .errors import ApiError

    if not ds:
        raise ApiError(400, "missing_datastack", "datastack is required")
    resp = _get_permission_probe()(ds=ds)
    if resp is None:
        return None
    body = resp.get_json(silent=True) if resp.is_json else None
    if not isinstance(body, dict):
        return resp
    data = body.get("data")
    raise ApiError(
        resp.status_code,
        str(body.get("error") or "forbidden"),
        str(body.get("message") or "Not permitted on this datastack."),
        details={**(data if isinstance(data, dict) else {}), "datastack": ds},
    )


def datastack_view_required(func):
    """Route decorator: authenticate, then require `view` on the `ds` URL
    kwarg. Use on every route that takes `<ds>`; bare `@auth_required` is
    only for routes that return no datastack content."""

    @wraps(func)
    @auth_required
    def wrapper(*args, **kwargs):
        denied = require_datastack_view(kwargs.get("ds"))
        if denied is not None:
            return denied
        return func(*args, **kwargs)

    return wrapper


def can_view_datastack(ds: str) -> bool:
    """Quiet boolean form, for *filtering* (the datastack picker) rather
    than gating. Differs from `require_datastack_view` in two deliberate
    ways: it never spends middle-auth's rate-limited cache-refresh retry
    (a picker listing N datastacks the user lacks would burn it N times),
    and it counts a datastack whose only obstacle is an unaccepted
    terms-of-service as viewable — hiding it would leave a new user with an
    empty picker and no way to discover the accept form, which the gated
    routes surface as `missing_tos`. Any lookup failure reads as "no"."""
    if _DEV_BYPASS:
        return True
    from middle_auth_client.decorators import (
        dataset_from_table_id_from_request,
        has_permission,
    )

    user = flask.g.get("auth_user")
    if not user:
        return False
    try:
        dataset = dataset_from_table_id_from_request(
            ds, None, DATASTACK_NAMESPACE
        )
    except Exception as exc:  # noqa: BLE001 — fail closed on any lookup error
        logger.warning(
            "datastack_dataset_lookup_failed ds=%s error=%s", ds, type(exc).__name__
        )
        return False
    return has_permission(user, dataset, DATASTACK_PERMISSION, ignore_tos=True)


def current_token() -> str | None:
    # `flask.g.auth_token` is populated by middle-auth-client's
    # `@auth_required` decorator after it validates the cookie. With the
    # SPA's paste-token escape hatch removed, the cookie is the only auth
    # path — so this is the only place a token surfaces.
    return flask.g.get("auth_token")


def current_user_id() -> int | None:
    # `flask.g.auth_user` is populated by middle-auth-client alongside
    # `auth_token`. Public-access fallback sets `id: 0` (anonymous sentinel)
    # — callers that store per-user data (e.g. recipes) must refuse 0.
    # Returns None in dev-bypass mode (no auth_user populated) or when the
    # decorator hasn't run.
    if _DEV_BYPASS:
        return None
    user = flask.g.get("auth_user")
    if not user:
        return None
    return user.get("id")


def is_dev_bypass() -> bool:
    return _DEV_BYPASS
