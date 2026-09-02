"""Shutdown coordination for process-owned background resources."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("cdv.lifecycle")


def shutdown_app_resources(app: Any, *, wait: bool = True) -> None:
    """Stop one Flask app's background work in dependency order.

    The function is deliberately tolerant of partially initialized apps so it
    is safe from Gunicorn's worker-exit hook even when application boot failed.
    It is also idempotent: Gunicorn may exercise more than one exit path, while
    tests and CLI callers can invoke cleanup explicitly.

    New work is stopped before the shared L2 writer is drained. Revalidation
    jobs are allowed to finish first because a completed refresh may enqueue an
    L2 write as its final step.
    """
    extensions = getattr(app, "extensions", None)
    if not isinstance(extensions, dict):
        return
    if extensions.get("dcv_resources_shutdown"):
        return
    extensions["dcv_resources_shutdown"] = True

    decoration = extensions.get("dcv_decoration")
    warmer = getattr(decoration, "warmer", None)
    if warmer is not None:
        try:
            # An in-flight warmer job may enqueue an L2 write when it
            # completes, so it must be fully stopped before the writer pool.
            # Gunicorn's graceful-timeout remains the outer bound if an
            # upstream call hangs during pod termination.
            warmer.stop(wait=wait, timeout=None)
        except Exception:
            logger.exception("application_resource_shutdown_failed resource=warmer")

    for name, revalidator in (
        ("catalog_revalidator", extensions.get("dcv_catalog_revalidator")),
        ("decoration_revalidator", getattr(decoration, "executor", None)),
    ):
        if revalidator is not None:
            try:
                revalidator.shutdown(wait=wait)
            except Exception:
                logger.exception(
                    "application_resource_shutdown_failed resource=%s", name
                )

    l2_writer = extensions.get("dcv_l2_writer")
    if l2_writer is not None:
        try:
            l2_writer.shutdown(wait=wait, cancel_futures=not wait)
        except Exception:
            logger.exception("application_resource_shutdown_failed resource=l2_writer")

    logger.info("application_background_resources_stopped wait=%s", wait)
