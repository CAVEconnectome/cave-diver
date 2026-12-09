"""Bounded background-work executors.

:class:`BoundedExecutor` is the pool used for *optional* work — writes
whose loss costs a cache miss, never correctness. A plain
``ThreadPoolExecutor`` has an unbounded queue: when GCS slows down, the
L2 write path keeps accepting jobs and each queued closure pins a whole
DataFrame in memory, so a bucket outage turns into a pod OOM. Bounding
the queue converts that failure mode into a bounded, counted drop.

Contract differences from ``ThreadPoolExecutor``:

- ``submit`` never blocks and returns ``None`` when the queue is full
  (the job is dropped and ``dropped_count`` increments). Callers must
  treat a ``None`` return as "this work did not happen."
- ``submit`` after ``shutdown`` also returns ``None`` rather than
  raising, so a shutdown racing an in-flight request degrades to a
  dropped optional write.
- Job exceptions are logged and swallowed (the caller has no future to
  observe, by design).

The ``shutdown(wait=..., cancel_futures=...)`` signature matches
``ThreadPoolExecutor`` so ``services/lifecycle.py`` can drain it
unchanged.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

logger = logging.getLogger("cdv.executors")


DEFAULT_MAX_QUEUE = 64


class BoundedExecutor:
    """``ThreadPoolExecutor`` + a semaphore-bounded queue.

    Parameters
    ----------
    max_workers
        Threads in the underlying pool.
    max_queue
        Upper bound on *accepted-but-not-finished* jobs (running jobs
        included). Submissions beyond this are dropped, not queued.
    thread_name_prefix
        Passed through to the underlying pool.
    label
        Human-readable name used in drop warnings — e.g. ``"l2_writer"``.
    """

    def __init__(
        self,
        *,
        max_workers: int,
        max_queue: int = DEFAULT_MAX_QUEUE,
        thread_name_prefix: str = "cdv-bounded",
        label: str = "",
    ) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix
        )
        self.max_queue = max_queue
        self.label = label or thread_name_prefix
        self._slots = threading.Semaphore(max_queue)
        self._lock = threading.Lock()
        self._queued = 0
        self._dropped = 0
        self._closed = False

    # -- introspection ---------------------------------------------------

    def queue_depth(self) -> int:
        """Accepted jobs that have not finished yet (running included)."""
        with self._lock:
            return self._queued

    @property
    def dropped_count(self) -> int:
        """Total submissions refused because the queue was full or the
        executor was shut down. Monotonic for the life of the process."""
        with self._lock:
            return self._dropped

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "queue_depth": self._queued,
                "dropped": self._dropped,
                "max_queue": self.max_queue,
            }

    # -- submission ------------------------------------------------------

    def submit(
        self, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> "Future | None":
        """Queue `fn` for background execution.

        Returns the underlying future on acceptance, or ``None`` when the
        job was dropped (queue full, or the executor is shut down). Never
        blocks and never raises for a full queue — a dropped optional
        write is the designed outcome.
        """
        if not self._slots.acquire(blocking=False):
            with self._lock:
                self._dropped += 1
                dropped = self._dropped
            logger.warning(
                "bounded_executor_queue_full label=%s max_queue=%d dropped_total=%d",
                self.label, self.max_queue, dropped,
            )
            return None

        with self._lock:
            if self._closed:
                self._dropped += 1
                self._slots.release()
                logger.info(
                    "bounded_executor_submit_after_shutdown label=%s", self.label
                )
                return None
            self._queued += 1

        def _run() -> None:
            try:
                fn(*args, **kwargs)
            except Exception:
                logger.exception("bounded_executor_job_failed label=%s", self.label)
            finally:
                self._release_slot()

        try:
            return self._executor.submit(_run)
        except RuntimeError:
            # The pool was shut down between our `_closed` check and the
            # submit. Same outcome as a full queue: a counted drop.
            with self._lock:
                self._dropped += 1
            self._release_slot()
            logger.info("bounded_executor_submit_rejected label=%s", self.label)
            return None

    def _release_slot(self) -> None:
        with self._lock:
            if self._queued > 0:
                self._queued -= 1
        self._slots.release()

    # -- lifecycle -------------------------------------------------------

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """Mirror of ``ThreadPoolExecutor.shutdown`` so lifecycle drain
        code treats this and a raw pool identically."""
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)
