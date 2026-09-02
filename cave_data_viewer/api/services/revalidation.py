import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Protocol

from flask import Flask

logger = logging.getLogger("cdv.revalidation")


class Revalidator(Protocol):
    """Minimal submission contract consumed by SWR-backed registries."""

    def submit(self, key: Any, fn: Callable[[], None]) -> bool: ...


class RevalidationExecutor:
    """Background worker pool for SWR revalidations.

    `submit(key, fn)` runs `fn()` once on a background thread inside a fresh Flask
    app context. Re-submitting the same key while a revalidation is in flight is a
    no-op — duplicate work is skipped. Failures are logged and swallowed; SWR is
    self-healing because the next stale-hit will re-queue.
    """

    def __init__(
        self,
        app: Flask,
        *,
        max_workers: int,
        thread_name_prefix: str = "cdv-reval",
    ):
        self._app = app
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=thread_name_prefix,
        )
        self._in_flight: set[Any] = set()
        self._lock = threading.Lock()
        self._closed = False

    def submit(self, key: Any, fn: Callable[[], None]) -> bool:
        with self._lock:
            if self._closed:
                raise RuntimeError("revalidation executor is shut down")
            if key in self._in_flight:
                return False
            self._in_flight.add(key)

        def _run() -> None:
            logger.info("revalidation_start key=%r", key)
            try:
                with self._app.app_context():
                    fn()
                logger.info("revalidation_done key=%r", key)
            except Exception:
                logger.exception("revalidation_failed key=%r", key)
            finally:
                self._discard(key)

        try:
            future = self._executor.submit(_run)
        except Exception:
            self._discard(key)
            raise

        # A queued job canceled by shutdown never enters `_run`, so its
        # `finally` block cannot clear the stampede-protection key.
        def _clear_if_cancelled(completed, _key=key) -> None:
            if completed.cancelled():
                self._discard(_key)

        future.add_done_callback(_clear_if_cancelled)

        return True

    def is_in_flight(self, key: Any) -> bool:
        with self._lock:
            return key in self._in_flight

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _discard(self, key: Any) -> None:
        with self._lock:
            self._in_flight.discard(key)
