from __future__ import annotations

import threading
import time

import pytest

from log_csv_gather.web.jobs import JobAlreadyRunning, JobManager


def test_job_manager_runs_job_and_records_structured_progress_and_latest_first_feed() -> None:
    manager = JobManager()

    def action(progress):
        progress({"phase": "processing", "current": 1, "total": 2, "message": "first file"})
        progress({"phase": "processing", "current": 2, "total": 2, "message": "second file", "feed": True})
        return {"summary": "ok"}

    job = manager.start("doctor", action)
    finished = manager.wait(job.id, timeout=2)

    assert finished.status == "succeeded"
    assert finished.progress[-1] == {
        "phase": "processing",
        "current": 2,
        "total": 2,
        "message": "second file",
        "feed": True,
    }
    assert finished.latest_progress == finished.progress[-1]
    assert finished.result == {"summary": "ok"}
    assert [event["message"] for event in manager.feed(limit=10)] == [
        "succeeded doctor",
        "second file",
        "started doctor",
        "queued doctor",
    ]


def test_job_manager_normalizes_string_progress_without_adding_feed_noise() -> None:
    manager = JobManager()

    def action(progress):
        progress("plain message")
        return {"summary": "ok"}

    job = manager.start("auth", action)
    finished = manager.wait(job.id, timeout=2)

    assert finished.progress == [
        {"phase": "running", "message": "plain message", "current": None, "total": None}
    ]
    assert [event["message"] for event in manager.feed(limit=10)] == [
        "succeeded auth",
        "started auth",
        "queued auth",
    ]


def test_job_manager_distinguishes_failed_doctor_health_result_in_feed() -> None:
    manager = JobManager()

    job = manager.start(
        "doctor",
        lambda progress: {
            "ok": False,
            "checks": {"source_timezone": "failed"},
            "line": "doctor: source_timezone=failed",
        },
    )
    finished = manager.wait(job.id, timeout=2)

    assert finished.status == "succeeded"
    assert finished.error is None
    assert finished.result["ok"] is False
    assert manager.feed(limit=1)[0]["message"] == "completed doctor: health checks failed"


def test_job_manager_rejects_any_overlapping_action_and_exposes_active_job() -> None:
    manager = JobManager()
    release = threading.Event()

    def slow_action(progress):
        progress("waiting")
        release.wait(timeout=2)
        return {"summary": "done"}

    first = manager.start("upload-once", slow_action)
    deadline = time.time() + 2
    while manager.get(first.id).status != "running" and time.time() < deadline:
        time.sleep(0.01)

    assert manager.active_job() is first

    with pytest.raises(JobAlreadyRunning) as exc:
        manager.start("doctor", lambda progress: {"summary": "second"})

    release.set()
    manager.wait(first.id, timeout=2)
    assert exc.value.existing_job_id == first.id
    assert exc.value.existing_action == "upload-once"
    assert manager.active_job() is None


def test_job_manager_snapshots_are_copied_while_holding_the_lock() -> None:
    manager = JobManager()
    release = threading.Event()

    def slow_action(progress):
        progress({"phase": "waiting", "message": "waiting"})
        release.wait(timeout=2)
        return {"summary": "done"}

    job = manager.start("doctor", slow_action)
    deadline = time.time() + 2
    snapshot = None
    while snapshot is None and time.time() < deadline:
        snapshot = manager.active_job_snapshot()
        time.sleep(0.01)

    assert snapshot is not None
    snapshot["progress"].append({"phase": "mutated outside manager"})
    assert manager.get_snapshot(job.id)["progress"] != snapshot["progress"]

    release.set()
    manager.wait(job.id, timeout=2)


def test_job_manager_runs_finalizer_after_completion_callback_on_failure() -> None:
    events: list[str] = []
    manager = JobManager(completion_callback=lambda job: events.append(f"completed:{job.status}"))

    def failed_action(progress):
        raise RuntimeError("boom")

    job = manager.start("doctor", failed_action, finalizer=lambda: events.append("finalized"))
    finished = manager.wait(job.id, timeout=2)

    assert finished.status == "failed"
    assert events == ["completed:failed", "finalized"]
