"""Gunicorn hooks for the cave-diver container entrypoint."""

from cave_data_viewer.api.services.lifecycle import shutdown_app_resources


def worker_exit(server, worker) -> None:
    """Drain resources owned by the Flask app before the worker exits."""
    shutdown_app_resources(getattr(worker, "wsgi", None), wait=True)
