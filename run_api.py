"""Local dev entrypoint. Production runs gunicorn against
`cave_data_viewer.api:create_app()` — see the Dockerfile CMD.
"""

import os

from cave_data_viewer.api import create_app


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


if __name__ == "__main__":
    app = create_app()
    port = int(os.environ.get("CDV_PORT", "5001"))
    # Loopback by default. `app.run` binds a development server with no
    # request limits and (in debug) an interactive console; 0.0.0.0 put
    # that on every interface of whatever machine ran this. Set CDV_HOST
    # deliberately (e.g. inside a container) to widen it.
    host = os.environ.get("CDV_HOST") or "127.0.0.1"
    # Werkzeug's debugger executes arbitrary code from the browser via
    # its PIN-protected console. Tie it to the same switch that already
    # marks "this is a local dev process" rather than leaving it on
    # unconditionally.
    debug = _truthy("CDV_DEV_AUTH_BYPASS")
    app.run(host=host, port=port, debug=debug)
