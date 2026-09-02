"""Shutdown coordination for process-owned background resources."""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger("cdv.lifecycle")

# Upper bound on the final L2 drain. `Executor.shutdown(wait=True)` takes no
# timeout, so the drain runs on a helper thread we join with a deadline; a
# GCS write wedged behind a network partition must not outlast Gunicorn's
# graceful timeout and turn a rolling restart into a stuck pod.
_L2_DRAIN_TIMEOUT_SECONDS = 60.0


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

    # Request-path cold decoration fetches. Dropped between the
    # revalidators and the L2 drain: a cold fetch never enqueues an L2
    # write of its own (its caller does, on the request thread, which is
    # already gone by shutdown), so nothing downstream is waiting on it —
    # and unlike a revalidation it has a live HTTP request behind it that
    # has already given up. `cancel_futures=True` + `wait=False` means a
    # queued fetch is dropped outright and an in-flight one is left to
    # exit with the process rather than holding the exit hook open.
    cold_fetch_pool = extensions.get("dcv_cold_fetch_pool")
    if cold_fetch_pool is not None:
        try:
            cold_fetch_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            logger.exception(
                "application_resource_shutdown_failed resource=cold_fetch_pool"
            )

    l2_writer = extensions.get("dcv_l2_writer")
    if l2_writer is not None:
        try:
            _drain_l2_writer(l2_writer, wait=wait)
        except Exception:
            logger.exception("application_resource_shutdown_failed resource=l2_writer")

    logger.info("application_background_resources_stopped wait=%s", wait)


def _drain_l2_writer(l2_writer: Any, *, wait: bool) -> None:
    """Flush pending GCS cache writes, but never unboundedly.

    `wait=False` is the "drop everything now" path. `wait=True` gives the
    queue `_L2_DRAIN_TIMEOUT_SECONDS` to flush; because
    `ThreadPoolExecutor.shutdown` has no timeout parameter, the blocking
    call runs on a daemon helper thread that we join with a deadline. If
    the deadline passes we issue a second, non-blocking shutdown that
    cancels whatever is still queued and return — the abandoned upload is
    a lost cache entry, which the next request refetches, whereas a hung
    worker-exit hook is a stuck pod.
    """
    if not wait:
        l2_writer.shutdown(wait=False, cancel_futures=True)
        return

    drainer = threading.Thread(
        target=l2_writer.shutdown,
        kwargs={"wait": True, "cancel_futures": False},
        name="cdv-l2-drain",
        daemon=True,
    )
    drainer.start()
    drainer.join(timeout=_L2_DRAIN_TIMEOUT_SECONDS)
    if drainer.is_alive():
        logger.warning(
            "l2_writer_drain_timeout seconds=%s — cancelling queued writes",
            _L2_DRAIN_TIMEOUT_SECONDS,
        )
        l2_writer.shutdown(wait=False, cancel_futures=True)
