"""Concurrency and failure-contract tests for RevalidationExecutor."""

from __future__ import annotations

import logging
import threading
import time

from flask import Flask, current_app

from cave_data_viewer.api.services.revalidation import RevalidationExecutor


def _wait_until(predicate, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_deduplicates_in_flight_key_and_supplies_app_context():
    app = Flask(__name__)
    app.config["MARKER"] = "inside-context"
    executor = RevalidationExecutor(app, max_workers=1)
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    observed: list[str] = []

    def work() -> None:
        observed.append(current_app.config["MARKER"])
        started.set()
        release.wait(timeout=1)
        completed.set()

    try:
        assert executor.submit(("catalog", "ds"), work) is True
        assert started.wait(timeout=1)
        assert executor.submit(("catalog", "ds"), work) is False
        release.set()
        assert completed.wait(timeout=1)
        assert _wait_until(lambda: not executor.is_in_flight(("catalog", "ds")))
        assert observed == ["inside-context"]
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_failure_is_logged_swallowed_and_key_can_be_retried(caplog):
    app = Flask(__name__)
    executor = RevalidationExecutor(app, max_workers=1)
    attempted = threading.Event()
    retried = threading.Event()

    def fail() -> None:
        attempted.set()
        raise OSError("catalog unavailable")

    try:
        with caplog.at_level(logging.ERROR, logger="cdv.revalidation"):
            assert executor.submit("same-key", fail) is True
            assert attempted.wait(timeout=1)
            assert _wait_until(lambda: not executor.is_in_flight("same-key"))

        assert any("revalidation_failed" in record.message for record in caplog.records)
        assert executor.submit("same-key", retried.set) is True
        assert retried.wait(timeout=1)
    finally:
        executor.shutdown(wait=True)


def test_submit_after_shutdown_returns_false_without_leaking_key(caplog):
    """A revalidation is optional work — the caller already holds a
    servable stale value. A submit that races a rolling restart must
    therefore report "not queued", not throw out of an otherwise fine
    request."""
    executor = RevalidationExecutor(Flask(__name__), max_workers=1)
    executor.shutdown(wait=True)

    with caplog.at_level(logging.INFO, logger="cdv.revalidation"):
        assert executor.submit("closed", lambda: None) is False
    assert not executor.is_in_flight("closed")
    assert executor.in_flight_count() == 0
    assert any(
        "revalidation_skipped_shutdown" in record.message
        for record in caplog.records
    )


def test_stats_track_submitted_failed_and_in_flight():
    executor = RevalidationExecutor(Flask(__name__), max_workers=1)
    try:
        assert executor.stats() == {"in_flight": 0, "submitted": 0, "failed": 0}

        done = threading.Event()

        def boom() -> None:
            try:
                raise OSError("nope")
            finally:
                done.set()

        assert executor.submit("k1", boom) is True
        assert done.wait(timeout=1)
        assert _wait_until(lambda: executor.stats()["failed"] == 1)

        assert executor.submit("k2", lambda: None) is True
        assert _wait_until(lambda: executor.in_flight_count() == 0)
        stats = executor.stats()
        assert stats["submitted"] == 2
        assert stats["failed"] == 1
        assert stats["in_flight"] == 0

        # Dedup-skipped submits are not counted as submissions.
        release = threading.Event()
        started = threading.Event()
        executor.submit("k3", lambda: (started.set(), release.wait(timeout=1)))
        assert started.wait(timeout=1)
        assert executor.submit("k3", lambda: None) is False
        assert executor.stats()["submitted"] == 3
        release.set()
    finally:
        executor.shutdown(wait=True)


def test_shutdown_clears_keys_for_jobs_cancelled_before_start():
    executor = RevalidationExecutor(Flask(__name__), max_workers=1)
    started = threading.Event()
    release = threading.Event()

    def occupy_worker() -> None:
        started.set()
        release.wait(timeout=1)

    assert executor.submit("running", occupy_worker) is True
    assert started.wait(timeout=1)
    assert executor.submit("queued", lambda: None) is True

    executor.shutdown(wait=False)
    assert _wait_until(lambda: not executor.is_in_flight("queued"))
    release.set()
    assert _wait_until(lambda: not executor.is_in_flight("running"))
    executor.shutdown(wait=True)
