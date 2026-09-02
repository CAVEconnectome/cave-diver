"""BoundedExecutor — the queue bound that keeps optional writes optional.

The L2 writer closes over whole DataFrames, so an unbounded queue turns a
GCS slowdown into unbounded memory growth. These tests pin the contract
the cache layer relies on: `submit` never blocks, returns None instead of
raising when it cannot accept work, and the drops are counted.
"""

from __future__ import annotations

import logging
import threading

from cave_data_viewer.api.services.executors import BoundedExecutor


def _blocking_job(started: threading.Event, release: threading.Event):
    def _job():
        started.set()
        release.wait(timeout=5)

    return _job


def test_submits_run_and_drain_the_queue():
    executor = BoundedExecutor(max_workers=2, max_queue=4, label="test")
    try:
        done = threading.Event()
        assert executor.submit(done.set) is not None
        assert done.wait(timeout=2)
        assert executor.dropped_count == 0
    finally:
        executor.shutdown(wait=True)


def test_full_queue_drops_instead_of_blocking(caplog):
    executor = BoundedExecutor(max_workers=1, max_queue=2, label="l2_writer")
    started = threading.Event()
    release = threading.Event()
    try:
        # Fill the queue: one running + one queued == max_queue.
        assert executor.submit(_blocking_job(started, release)) is not None
        assert started.wait(timeout=2)
        assert executor.submit(lambda: None) is not None
        assert executor.queue_depth() == 2

        with caplog.at_level(logging.WARNING, logger="cdv.executors"):
            assert executor.submit(lambda: None) is None
        assert executor.dropped_count == 1
        assert any(
            "bounded_executor_queue_full" in record.message
            for record in caplog.records
        )
        assert any("l2_writer" in record.getMessage() for record in caplog.records)
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_slots_are_returned_after_a_job_finishes():
    executor = BoundedExecutor(max_workers=1, max_queue=1, label="test")
    try:
        for _ in range(5):
            done = threading.Event()
            assert executor.submit(done.set) is not None
            assert done.wait(timeout=2)
        assert executor.dropped_count == 0
        assert executor.queue_depth() == 0
    finally:
        executor.shutdown(wait=True)


def test_a_failing_job_still_releases_its_slot():
    executor = BoundedExecutor(max_workers=1, max_queue=1, label="test")
    try:
        failed = threading.Event()

        def _boom():
            try:
                raise RuntimeError("write failed")
            finally:
                failed.set()

        assert executor.submit(_boom) is not None
        assert failed.wait(timeout=2)
        # Slot recovered despite the exception — otherwise one bad write
        # permanently shrinks the queue.
        done = threading.Event()
        for _ in range(20):
            if executor.submit(done.set) is not None:
                break
            threading.Event().wait(0.01)
        assert done.wait(timeout=2)
    finally:
        executor.shutdown(wait=True)


def test_submit_after_shutdown_returns_none(caplog):
    executor = BoundedExecutor(max_workers=1, max_queue=4, label="test")
    executor.shutdown(wait=True)
    with caplog.at_level(logging.INFO, logger="cdv.executors"):
        assert executor.submit(lambda: None) is None
    assert executor.dropped_count == 1


def test_stats_shape():
    executor = BoundedExecutor(max_workers=1, max_queue=7, label="test")
    try:
        assert executor.stats() == {
            "queue_depth": 0,
            "dropped": 0,
            "max_queue": 7,
        }
    finally:
        executor.shutdown(wait=True)


def test_shutdown_signature_matches_thread_pool_executor():
    """`services/lifecycle.py` drains the writer with
    `shutdown(wait=..., cancel_futures=...)` — both as keywords and via a
    helper thread's `kwargs`. Swapping in a BoundedExecutor must not
    require touching it."""
    executor = BoundedExecutor(max_workers=1, max_queue=2, label="test")
    executor.shutdown(wait=False, cancel_futures=True)

    executor2 = BoundedExecutor(max_workers=1, max_queue=2, label="test")
    thread = threading.Thread(
        target=executor2.shutdown,
        kwargs={"wait": True, "cancel_futures": False},
        daemon=True,
    )
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
