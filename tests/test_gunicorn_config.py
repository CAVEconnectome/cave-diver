"""Container-process lifecycle wiring."""

from unittest.mock import patch

from cave_data_viewer import gunicorn_config


def test_worker_exit_shuts_down_loaded_wsgi_app():
    app = object()
    worker = type("Worker", (), {"wsgi": app})()

    with patch.object(gunicorn_config, "shutdown_app_resources") as shutdown:
        gunicorn_config.worker_exit(object(), worker)

    shutdown.assert_called_once_with(app, wait=True)
