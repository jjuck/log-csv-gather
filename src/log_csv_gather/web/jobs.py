from __future__ import annotations

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

ProgressEvent = dict[str, Any]
ProgressInput = str | ProgressEvent
ProgressCallback = Callable[[ProgressInput], None]
JobCallable = Callable[[ProgressCallback], dict[str, Any]]
JobCompletionCallback = Callable[["Job"], None]
JobFinalizer = Callable[[], None]


class JobAlreadyRunning(RuntimeError):
    def __init__(self, action: str, existing_job_id: str, existing_action: str | None = None) -> None:
        running_action = existing_action or action
        super().__init__(f"{running_action} is already running as {existing_job_id}")
        self.action = action
        self.existing_job_id = existing_job_id
        self.existing_action = running_action


@dataclass
class Job:
    id: str
    action: str
    status: str = "queued"
    progress: list[ProgressEvent] = field(default_factory=list)
    latest_progress: ProgressEvent | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=lambda: _now())
    started_at: str | None = None
    ended_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "status": self.status,
            "progress": list(self.progress),
            "latest_progress": dict(self.latest_progress) if self.latest_progress else None,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


class JobManager:
    def __init__(
        self,
        max_workers: int = 2,
        feed_limit: int = 200,
        completion_callback: JobCompletionCallback | None = None,
    ) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._counter = itertools.count(1)
        self._feed_counter = itertools.count(1)
        self._jobs: dict[str, Job] = {}
        self._futures = {}
        self._feed: list[dict[str, Any]] = []
        self._feed_limit = feed_limit
        self._lock = threading.RLock()
        self._completion_callback = completion_callback

    def set_completion_callback(self, callback: JobCompletionCallback | None) -> None:
        with self._lock:
            self._completion_callback = callback

    def start(self, action: str, callback: JobCallable, finalizer: JobFinalizer | None = None) -> Job:
        with self._lock:
            existing = self._find_active()
            if existing:
                raise JobAlreadyRunning(action, existing.id, existing.action)
            job = Job(id=f"job-{next(self._counter)}", action=action)
            self._jobs[job.id] = job
            self._append_event_locked(job, f"queued {action}", "info")
            future = self._executor.submit(self._run_job, job.id, callback, finalizer)
            self._futures[job.id] = future
            return job

    def get(self, job_id: str) -> Job:
        with self._lock:
            return self._jobs[job_id]

    def get_or_none(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def get_snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def wait(self, job_id: str, timeout: float | None = None) -> Job:
        future = self._futures[job_id]
        future.result(timeout=timeout)
        return self.get(job_id)

    def feed(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self._feed[-limit:]))

    def active_job(self) -> Job | None:
        with self._lock:
            return self._find_active()

    def active_job_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            job = self._find_active()
            return job.to_dict() if job else None

    def has_active_jobs(self) -> bool:
        with self._lock:
            return self._find_active() is not None

    def _run_job(self, job_id: str, callback: JobCallable, finalizer: JobFinalizer | None) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.status = "running"
            job.started_at = _now()
            self._append_event_locked(job, f"started {job.action}", "info")

        def progress(event: ProgressInput) -> None:
            with self._lock:
                current = self._jobs[job_id]
                normalized = _normalize_progress(event)
                current.progress.append(normalized)
                current.latest_progress = normalized
                if normalized.get("feed"):
                    self._append_event_locked(current, str(normalized.get("message") or ""), "info")

        try:
            result = callback(progress)
        except Exception as exc:  # pragma: no cover - safety net
            with self._lock:
                job = self._jobs[job_id]
                job.status = "failed"
                job.error = str(exc)
                job.ended_at = _now()
                self._append_event_locked(job, f"failed {job.action}: {exc}", "error")
                self._run_completion_callback(job)
                self._run_finalizer(job, finalizer)
            return

        with self._lock:
            job = self._jobs[job_id]
            job.status = "succeeded"
            job.result = result
            job.ended_at = _now()
            if job.action == "doctor" and result.get("ok") is False:
                self._append_event_locked(job, "completed doctor: health checks failed", "error")
            else:
                self._append_event_locked(job, f"succeeded {job.action}", "info")
            self._run_completion_callback(job)
            self._run_finalizer(job, finalizer)

    def _find_active(self) -> Job | None:
        for job in self._jobs.values():
            if job.status in {"queued", "running"}:
                return job
        return None

    def _append_event_locked(self, job: Job, message: str, level: str) -> None:
        self._feed.append(
            {
                "id": next(self._feed_counter),
                "at": _now(),
                "job_id": job.id,
                "action": job.action,
                "level": level,
                "message": message,
            }
        )
        if len(self._feed) > self._feed_limit:
            del self._feed[: len(self._feed) - self._feed_limit]

    def _run_completion_callback(self, job: Job) -> None:
        callback = self._completion_callback
        if callback is None:
            return
        try:
            callback(job)
        except Exception:
            self._append_event_locked(job, f"failed to record action result for {job.action}", "error")

    def _run_finalizer(self, job: Job, finalizer: JobFinalizer | None) -> None:
        if finalizer is None:
            return
        try:
            finalizer()
        except Exception:
            self._append_event_locked(job, f"failed to finalize {job.action}", "error")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_progress(event: ProgressInput) -> ProgressEvent:
    if isinstance(event, dict):
        normalized = dict(event)
        normalized.setdefault("phase", "running")
        normalized.setdefault("message", "")
        normalized.setdefault("current", None)
        normalized.setdefault("total", None)
        return normalized
    return {
        "phase": "running",
        "message": str(event),
        "current": None,
        "total": None,
    }
