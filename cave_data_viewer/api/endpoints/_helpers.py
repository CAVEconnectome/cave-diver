"""Shared endpoint plumbing — request-bound CAVEclient construction
and Feature-Explorer source/feature-table/embedding resolution.

Kept separate from `api/cave.py` (which is intentionally Flask-free)
so route handlers dispatch through one function rather than
re-implementing the same try / except in every endpoint module.

CAVEclient helpers:

- :func:`request_client_or_401` — one-shot per-request client; the
  missing-token ``ValueError`` is translated into the API's standard
  401 shape. The route owns ``mat_version`` parsing (query string vs
  JSON body) and passes it in explicitly, so the dependence stays
  visible at the call site rather than hidden in the helper.

- :func:`make_request_client_factory` — closure that constructs a
  CAVEclient on demand. Captures auth state at *construction* time so
  the closure remains usable after the Flask request context is gone
  (needed by background revalidators that outlive their originating
  request — see `services/decoration.py`).

Feature-Explorer resolution helpers consolidate the
config → source → feature-table / embedding lookup that ~every
``endpoints/embeddings.py`` handler runs at the top. Each translates
the underlying ``KeyError`` (or ``None`` source) into the appropriate
404 ``ApiError`` with the wire-contract code string.
"""

from flask import current_app, request

from ..auth import current_token, is_dev_bypass
from ..cave import request_client
from ..errors import ApiError
from ..services.datastack_config import load_datastack_config
from ..services.embeddings import (
    EmbeddingSpec,
    FeatureTableSpec,
    source_for,
)
from ..services.embeddings.runtime import parse_mat_version
from ..services.keys import is_live
from ..services.observability import log_context

# Re-exported so endpoint modules have one import for the "a CAVE call
# blew up" path. The implementation lives in `services/upstream.py`
# because service-layer modules (`services/embeddings/resolve.py`) need
# it too, and a service importing from `endpoints/` would invert the
# layering — and cycle, since this module imports `services.embeddings`.
from ..services.upstream import raise_upstream_or_502 as raise_upstream_or_502


def bind_request_context(
    ds: str | None = None,
    mat_version: int | str | None = None,
    **more,
) -> None:
    """Attach the identifying facts of this request to every log record it
    produces — one line at handler entry.

    A timing line that says a `/connectivity` call took 14 seconds is only
    half an answer; which datastack, which materialization, which neuron,
    and which user is the other half, and it is the half that decides
    whether the fix is a config change, a cache warm, or an apology. Pass
    whatever the handler knows: `root_id` (as a string — root ids exceed
    JS/JSON number precision and log consumers should never coerce them),
    `feature_table`, `table`.

    `live` is derived here rather than passed, so no caller can report a
    mode that disagrees with what the cache keys used. `user_id` is the
    numeric middle-auth id and never the email — logs are retained far
    longer than any consent to store an address in them.
    """
    from ..auth import current_user_id

    fields: dict = dict(more)
    if ds is not None:
        fields["datastack"] = ds
    # `log_context` drops None values, so a live-mode request contributes
    # `live: true` and no `mat_version` key — which is exactly the shape
    # the cache keys use.
    fields["mat_version"] = mat_version
    fields["live"] = is_live(mat_version)
    user_id = current_user_id()
    if user_id is not None:
        fields["user_id"] = user_id
    log_context(**fields)


def int_arg_or_422(
    name: str,
    default: int | None = None,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    """Read ``request.args[name]`` as an int, or raise ``ApiError(422)``.

    A bare ``int(request.args.get(...))`` is the single most common way an
    endpoint turns a typo'd query string into a 500 — ``?limit=abc`` and
    ``?mat_version=v661`` both raise ``ValueError`` outside any handler
    and land in the last-resort error handler as "internal error", which
    tells the caller nothing. This gives them the 422 they deserve, with
    a machine-readable ``invalid_<name>`` code.

    Absent or empty values return ``default`` (so ``?limit=`` behaves the
    same as omitting it — the SPA emits empty params for cleared inputs).

    ``minimum`` **rejects**: a value below it is a caller error and gets a
    422, because silently raising ``?offset=-5`` to 0 would serve a
    different page than asked for without saying so.

    ``maximum`` **clamps**: it is a service-side ceiling, not part of the
    caller's contract, and the endpoints that use it echo the effective
    value back in the response so a caller can notice the adjustment.
    """
    raw = request.args.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError) as exc:
        raise ApiError(
            422,
            f"invalid_{name}",
            f"{name} must be an integer, got {raw!r}",
        ) from exc
    if minimum is not None and value < minimum:
        raise ApiError(
            422,
            f"invalid_{name}",
            f"{name} must be >= {minimum}, got {value}",
        )
    if maximum is not None and value > maximum:
        return maximum
    return value


def int_or_422(raw, name: str) -> int:
    """Coerce an already-extracted value (JSON body field, list item) to
    an int, raising ``ApiError(422, "invalid_<name>")`` instead of letting
    a bare ``int()`` escape as a 500. The query-string counterpart is
    :func:`int_arg_or_422`."""
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(
            422,
            f"invalid_{name}",
            f"{name} must be an integer, got {raw!r}",
        ) from exc


def mat_version_arg_or_422(name: str = "mat_version") -> int | str | None:
    """Read ``request.args[name]`` as the int / ``"live"`` / ``None``
    tri-state every route uses, raising ``ApiError(422,
    "invalid_mat_version")`` on anything else.

    Delegates to :func:`services.embeddings.runtime.parse_mat_version`
    so the feature-explorer routes (which call it directly on both query
    strings and JSON bodies) and the connectivity-side routes cannot
    drift apart on what counts as a valid version.
    """
    try:
        return parse_mat_version(request.args.get(name))
    except ValueError as exc:
        raise ApiError(422, f"invalid_{name}", str(exc)) from exc


def _client_timeouts() -> dict[str, float]:
    """Socket-timeout kwargs for `request_client`, read from app config."""
    return {
        "connect_timeout": float(current_app.config["CAVE_CONNECT_TIMEOUT_SECONDS"]),
        "read_timeout": float(current_app.config["CAVE_READ_TIMEOUT_SECONDS"]),
    }


def request_client_or_401(ds: str, mat_version: int | str | None):
    """Per-request CAVEclient; raises ``ApiError(401)`` if no auth is
    available. ``mat_version`` is explicit so the route handler keeps
    visible control over where it came from (query string vs body)."""
    try:
        return request_client(
            datastack_name=ds,
            server_address=current_app.config["GLOBAL_SERVER_ADDRESS"],
            auth_token=current_token(),
            dev_bypass=is_dev_bypass(),
            materialize_version=mat_version,
            **_client_timeouts(),
        )
    except ValueError as exc:
        raise ApiError(401, "no_auth_token", str(exc)) from exc


def resolve_ft_or_404(ds: str, feature_table_id: str):
    """Standard Feature-Explorer feature-table resolution.

    Returns ``(cfg, src, ft)``. Raises ``ApiError(404,
    "feature_explorer_disabled")`` when the datastack hasn't enabled
    the explorer, or ``ApiError(404, "feature_table_not_found")``
    when the ID doesn't match any table. Handlers that don't need
    ``src`` (most) can destructure with ``cfg, _, ft = ...``;
    distance_to_set and resolve_roots use ``src`` for downstream
    lookups.
    """
    cfg = load_datastack_config(ds)
    src = source_for(ds, cfg)
    if src is None:
        raise ApiError(
            404,
            "feature_explorer_disabled",
            f"datastack {ds!r} does not enable the feature explorer",
        )
    try:
        ft: FeatureTableSpec = src.resolve_feature_table(feature_table_id)
    except KeyError as exc:
        raise ApiError(404, "feature_table_not_found", str(exc)) from exc
    return cfg, src, ft


def resolve_embedding_or_404(
    ds: str, feature_table_id: str, embedding_id: str
):
    """Standard Feature-Explorer embedding resolution.

    Returns ``(cfg, ft, emb)``. Raises ``ApiError(404,
    "feature_explorer_disabled")`` when the datastack hasn't enabled
    the explorer, or ``ApiError(404, "embedding_not_found")`` when
    the ``(feature_table_id, embedding_id)`` pair doesn't match.
    ``src`` is intentionally not returned: every current caller
    discards it after the embedding resolves.
    """
    cfg = load_datastack_config(ds)
    src = source_for(ds, cfg)
    if src is None:
        raise ApiError(
            404,
            "feature_explorer_disabled",
            f"datastack {ds!r} does not enable the feature explorer",
        )
    try:
        ft, emb = src.resolve_embedding(feature_table_id, embedding_id)
    except KeyError as exc:
        raise ApiError(404, "embedding_not_found", str(exc)) from exc
    ft_typed: FeatureTableSpec = ft
    emb_typed: EmbeddingSpec = emb
    return cfg, ft_typed, emb_typed


def make_request_client_factory(ds: str, mat_version: int | str | None):
    """Build a closure that constructs a CAVEclient for ``ds`` at
    ``mat_version``. Auth state (token, dev_bypass flag, server
    address) is captured at construction time so the factory remains
    usable after the Flask request context is gone."""
    token = current_token()
    bypass = is_dev_bypass()
    server_address = current_app.config["GLOBAL_SERVER_ADDRESS"]
    timeouts = _client_timeouts()

    def factory():
        return request_client(
            datastack_name=ds,
            server_address=server_address,
            auth_token=token,
            dev_bypass=bypass,
            materialize_version=mat_version,
            **timeouts,
        )

    return factory
