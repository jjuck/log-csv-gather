from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, TypeVar

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from log_csv_gather.active_config import ActiveConfigError, ActiveConfigManager
from log_csv_gather.field_status import field_status_overview
from log_csv_gather.collection import DEFAULT_GAP_MINUTES, MAX_DAYS, collection_overview
from log_csv_gather.config import AppConfig, ConfigError, update_scheduler_settings
from log_csv_gather.operation_lock import OperationFileLock, OperationLockUnavailable
from log_csv_gather.scanner import CURRENT_MES_LOG_TYPES, RANC_LOG_TYPES, RANC_SOURCE_FOLDERS
from log_csv_gather.scheduler import ScheduledTaskStatus, SchedulerError, WindowsTaskScheduler
from log_csv_gather.state import reset_state_database
from log_csv_gather.web.actions import (
    ActionRunner,
    DefaultActionRunner,
    ack_excel_notice,
    allowed_actions_for_role,
    local_status_payload,
    record_action_result,
    tail_log_lines,
)
from log_csv_gather.web.jobs import JobAlreadyRunning, JobManager
from log_csv_gather.web.folder_picker import FolderPickerBusy, FolderPickerUnavailable, pick_folder
from log_csv_gather.web.local_browser import list_drives, list_folders, validate_local_path
from log_csv_gather.web.runtime import build_url

WEB_DIR = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(WEB_DIR / "templates"))
MAX_SCHEDULER_INTERVAL_HOURS = 23
SCHEDULER_STATUS_CACHE_TTL_SECONDS = 25.0
BlockingResult = TypeVar("BlockingResult")


class SchedulerRequest(BaseModel):
    interval_minutes: int | None = Field(default=None, ge=1, le=1439)
    enabled: bool | None = None
    task_name: str | None = None


class RoleSwitchRequest(BaseModel):
    role: str


class ExcelNoticeAckRequest(BaseModel):
    source_path: str = Field(min_length=1)


class PickFolderRequest(BaseModel):
    target: str = "source_root"
    initial: str | None = None


PICK_FOLDER_TITLES = {
    "source_root": "검사 로그 폴더 선택",
    "download_root": "받은 로그를 저장할 폴더 선택",
}


class PathValidationRequest(BaseModel):
    role: str
    path: str
    source_profile: str | None = None


class SetupRequest(BaseModel):
    role: str
    # 현장 PC는 화면에서 검사기 이름만 받으므로 비워 보낼 수 있다(검사기 이름으로 채운다).
    pc_id: str | None = None
    drive_root_folder_id: str
    source_profile: str | None = None
    machine_id: str | None = None
    source_root: str | None = None
    download_root: str | None = None


def _scheduler_interval_hours(interval_minutes: int) -> int:
    return min(MAX_SCHEDULER_INTERVAL_HOURS, max(1, (interval_minutes + 59) // 60))


def _validate_setup_path(
    role: str,
    path: str | Path,
    source_profile: str | None = None,
) -> dict[str, object]:
    if role != "uploader" or source_profile in {None, "legacy_summary"}:
        return validate_local_path(role, path)

    expected_by_profile = {
        "current_mes_daily": list(CURRENT_MES_LOG_TYPES),
        "ranc_daily": [RANC_SOURCE_FOLDERS.get(log_type, log_type) for log_type in RANC_LOG_TYPES],
    }
    root = Path(path).expanduser().resolve(strict=False)
    if source_profile not in expected_by_profile:
        return {
            "role": role,
            "source_profile": source_profile,
            "path": str(root),
            "status": "error",
            "message": "unknown source profile",
            "found": [],
            "missing": [],
            "found_count": 0,
        }
    expected = expected_by_profile[source_profile]
    if not root.exists() or not root.is_dir():
        return {
            "role": role,
            "source_profile": source_profile,
            "path": str(root),
            "status": "error",
            "message": "log root folder was not found",
            "found": [],
            "missing": expected,
            "found_count": 0,
        }
    found = [name for name in expected if (root / name).is_dir()]
    missing = [name for name in expected if name not in found]
    complete = len(found) == len(expected)
    return {
        "role": role,
        "source_profile": source_profile,
        "path": str(root),
        "status": "ok" if complete else "warning",
        "message": (
            "source profile log root folder was found"
            if complete
            else "log root folder exists, but expected source folders are missing"
        ),
        "found": found,
        "missing": missing,
        "found_count": len(found),
    }


def create_app(
    config: AppConfig,
    config_path: Path,
    port: int,
    job_manager: JobManager | None = None,
    action_runner: ActionRunner | None = None,
    scheduler_service_factory: Callable[[AppConfig], WindowsTaskScheduler] | None = None,
    folder_picker: Callable[[str, str | None], str | None] | None = None,
) -> FastAPI:
    app = FastAPI(title="Log CSV Gather Local Dashboard", docs_url=None, redoc_url=None)
    app.state.config = config
    app.state.config_path = Path(config_path)
    app.state.port = port
    app.state.folder_picker = folder_picker or pick_folder
    app.state.job_manager = job_manager or JobManager()
    app.state.action_runner = action_runner or DefaultActionRunner(config, Path(config_path))
    app.state.scheduler_service_factory = scheduler_service_factory or (
        lambda current_config: WindowsTaskScheduler(current_config, config_path=current_config_path())
    )
    app.state.operation_gate = asyncio.Lock()
    app.state.doctor_verification_required = False
    app.state.scheduler_status_cache = None
    app.state.scheduler_status_cache_expires_at = 0.0
    app.state.scheduler_status_lock = asyncio.Lock()
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    def current_config() -> AppConfig:
        return app.state.config

    def current_config_path() -> Path:
        return app.state.config_path

    def handle_job_completion(job) -> None:
        record_action_result(current_config(), job)
        if (
            job.action == "doctor"
            and job.status == "succeeded"
            and job.result
            and job.result.get("ok") is True
        ):
            app.state.doctor_verification_required = False

    app.state.job_manager.set_completion_callback(handle_job_completion)

    def reject_if_job_active(operation: str) -> None:
        active_job = app.state.job_manager.active_job_snapshot()
        if active_job is None:
            return
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"cannot {operation} while {active_job['action']} is running",
                "existing_job_id": active_job["id"],
                "existing_action": active_job["action"],
            },
        )

    def acquire_process_lock(operation: str) -> OperationFileLock:
        lock = OperationFileLock(current_config_path())
        try:
            lock.acquire()
        except OperationLockUnavailable as exc:
            raise HTTPException(
                status_code=409,
                detail={"message": f"cannot {operation}: {exc}", "external_operation": True},
            ) from exc
        return lock

    async def run_blocking(
        function: Callable[..., BlockingResult],
        *args: object,
        **kwargs: object,
    ) -> BlockingResult:
        worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        cancellation: asyncio.CancelledError | None = None
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError as exc:
                cancellation = exc
                current_task = asyncio.current_task()
                if current_task is not None:
                    current_task.uncancel()
            except BaseException:
                break
        if cancellation is not None:
            if not worker.cancelled():
                worker.exception()
            raise cancellation
        return worker.result()

    def invalidate_scheduler_status_cache() -> None:
        app.state.scheduler_status_cache = None
        app.state.scheduler_status_cache_expires_at = 0.0

    def cache_scheduler_status(status: ScheduledTaskStatus) -> None:
        if status.error:
            invalidate_scheduler_status_cache()
            return
        app.state.scheduler_status_cache = status
        app.state.scheduler_status_cache_expires_at = time.monotonic() + SCHEDULER_STATUS_CACHE_TTL_SECONDS

    def apply_config(updated_config: AppConfig, updated_config_path: str | Path | None = None) -> None:
        app.state.config = updated_config
        if updated_config_path is not None:
            app.state.config_path = Path(updated_config_path)
        if action_runner is None:
            app.state.action_runner = DefaultActionRunner(updated_config, current_config_path())
        invalidate_scheduler_status_cache()

    def scheduler_service(scheduler_config: AppConfig):
        return app.state.scheduler_service_factory(scheduler_config)

    def active_config_manager() -> ActiveConfigManager:
        return ActiveConfigManager(current_config_path())

    async def cached_scheduler_status() -> ScheduledTaskStatus:
        async with app.state.scheduler_status_lock:
            cached_status = app.state.scheduler_status_cache
            if cached_status is not None and time.monotonic() < app.state.scheduler_status_cache_expires_at:
                return cached_status
            scheduler_config = current_config()
            status = await run_blocking(lambda: scheduler_service(scheduler_config).status())
            cache_scheduler_status(status)
            return status

    async def run_scheduler_mutation(
        scheduler_config: AppConfig,
        method_name: str,
        *args: object,
        **kwargs: object,
    ) -> ScheduledTaskStatus:
        def invoke() -> ScheduledTaskStatus:
            service = scheduler_service(scheduler_config)
            method = getattr(service, method_name)
            return method(*args, **kwargs)

        return await run_blocking(invoke)

    async def scheduler_status_and_unregister_if_needed(
        scheduler_config: AppConfig,
    ) -> tuple[ScheduledTaskStatus, bool]:
        invalidate_scheduler_status_cache()

        def check_and_unregister() -> tuple[ScheduledTaskStatus, bool]:
            service = scheduler_service(scheduler_config)
            status = service.status()
            if not status.registered:
                return status, False
            return service.unregister(), True

        return await run_blocking(check_and_unregister)

    @app.middleware("http")
    async def no_store_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        cfg = current_config()
        return {
            "ok": True,
            "app": "log-csv-gather",
            "role": cfg.role,
            "pc_id": cfg.pc_id,
            "host": cfg.web.host,
            "port": port,
            "url": build_url(cfg.web.host, port),
            "config_path": str(current_config_path()),
            "state_dir": str(cfg.state_dir),
        }

    @app.post("/api/actions/{action}", status_code=202)
    async def start_action(action: str) -> dict[str, object]:
        async with app.state.operation_gate:
            cfg = current_config()
            if action not in allowed_actions_for_role(cfg.role):
                raise HTTPException(status_code=403, detail=f"{action} is not allowed for role {cfg.role}")
            manager: JobManager = app.state.job_manager
            runner: Callable = app.state.action_runner
            reject_if_job_active(f"start {action}")
            process_lock = acquire_process_lock(f"start {action}")
            try:
                job = manager.start(
                    action,
                    lambda progress: runner(action, progress),
                    finalizer=process_lock.release,
                )
            except JobAlreadyRunning as exc:
                process_lock.release()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": str(exc),
                        "existing_job_id": exc.existing_job_id,
                        "existing_action": exc.existing_action,
                    },
                ) from exc
            except BaseException:
                process_lock.release()
                raise
        return {"job_id": job.id, "action": job.action, "status": job.status}

    @app.get("/api/jobs/active")
    async def get_active_job() -> dict[str, object]:
        manager: JobManager = app.state.job_manager
        return {"job": manager.active_job_snapshot()}

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, object]:
        manager: JobManager = app.state.job_manager
        job = manager.get_snapshot(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        return job

    @app.get("/api/feed")
    async def get_feed(limit: int = Query(50, ge=1, le=200)) -> dict[str, object]:
        manager: JobManager = app.state.job_manager
        return {"events": manager.feed(limit=limit)}

    @app.get("/api/status")
    async def get_status(details: bool = False) -> dict[str, object]:
        return local_status_payload(current_config(), details=details)

    @app.post("/api/excel-notices/ack")
    async def acknowledge_excel_notice(request: ExcelNoticeAckRequest) -> dict[str, object]:
        if not ack_excel_notice(current_config(), request.source_path):
            raise HTTPException(status_code=404, detail="알림을 찾을 수 없습니다. 화면을 새로고침해 주세요.")
        return {"acknowledged": True, "source_path": request.source_path}

    @app.post("/api/state/reset")
    async def reset_local_state() -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("reset local state")
            with acquire_process_lock("reset local state"):
                state_db = current_config().state_dir / "state.sqlite"
                return await run_blocking(reset_state_database, state_db)

    @app.get("/api/collection")
    async def get_collection(
        days: int = Query(14, ge=1, le=MAX_DAYS),
        gap_minutes: int = Query(DEFAULT_GAP_MINUTES, ge=10, le=24 * 60),
    ) -> dict[str, object]:
        return await run_blocking(collection_overview, current_config(), days, gap_minutes)

    @app.get("/api/field-status")
    async def get_field_status() -> dict[str, object]:
        cfg = current_config()
        if cfg.role != "downloader":
            return {"synced_at": None, "uploaders": []}
        return await run_blocking(field_status_overview, cfg.state_dir)

    @app.get("/api/logs/tail")
    async def get_log_tail(lines: int = Query(100, ge=1, le=1000)) -> dict[str, object]:
        return {"lines": tail_log_lines(current_config(), lines=lines)}

    @app.get("/api/local/drives")
    async def get_local_drives() -> dict[str, object]:
        return {"drives": list_drives()}

    @app.get("/api/local/folders")
    async def get_local_folders(path: str = Query(..., min_length=1)) -> dict[str, object]:
        return list_folders(path)

    @app.post("/api/local/pick-folder")
    async def pick_local_folder(payload: PickFolderRequest) -> dict[str, object]:
        """윈도우 폴더 선택 창을 띄운다. 창을 띄울 수 없으면 supported=false로 알려 웹 폴더 탐색기를 쓰게 한다."""
        title = PICK_FOLDER_TITLES.get(payload.target, "폴더 선택")
        try:
            path = await run_blocking(app.state.folder_picker, title, payload.initial)
        except FolderPickerBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FolderPickerUnavailable as exc:
            return {"supported": False, "path": None, "message": str(exc)}
        return {"supported": True, "path": path, "cancelled": path is None}

    @app.post("/api/local/validate-path")
    async def validate_path(payload: PathValidationRequest) -> dict[str, object]:
        return _validate_setup_path(payload.role, payload.path, payload.source_profile)

    @app.get("/api/scheduler")
    async def get_scheduler() -> dict[str, object]:
        return (await cached_scheduler_status()).to_dict()

    @app.post("/api/scheduler/register")
    async def register_scheduler(payload: SchedulerRequest | None = None) -> dict[str, object]:
        request_payload = payload or SchedulerRequest()
        async with app.state.operation_gate:
            reject_if_job_active("register the scheduler")
            with acquire_process_lock("register the scheduler"):
                try:
                    async with app.state.scheduler_status_lock:
                        invalidate_scheduler_status_cache()
                        updated_config = await run_blocking(
                            update_scheduler_settings,
                            current_config_path(),
                            enabled=request_payload.enabled,
                            interval_minutes=request_payload.interval_minutes,
                            task_name=request_payload.task_name,
                        )
                        apply_config(updated_config)
                        status = await run_scheduler_mutation(
                            updated_config,
                            "register_or_update",
                            interval_minutes=updated_config.scheduler.interval_minutes,
                            enabled=updated_config.scheduler.enabled,
                        )
                        cache_scheduler_status(status)
                except (ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        return status.to_dict()

    @app.post("/api/scheduler/unregister")
    async def unregister_scheduler() -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("unregister the scheduler")
            with acquire_process_lock("unregister the scheduler"):
                try:
                    async with app.state.scheduler_status_lock:
                        invalidate_scheduler_status_cache()
                        scheduler_config = current_config()
                        unregistered_status = await run_scheduler_mutation(scheduler_config, "unregister")
                        updated_config = await run_blocking(
                            update_scheduler_settings,
                            current_config_path(),
                            enabled=False,
                        )
                        apply_config(updated_config)
                        status = replace(
                            unregistered_status,
                            configured_enabled=updated_config.scheduler.enabled,
                            configured_interval_minutes=updated_config.scheduler.interval_minutes,
                        )
                        cache_scheduler_status(status)
                except (ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        return status.to_dict()

    @app.post("/api/scheduler/enable")
    async def enable_scheduler() -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("enable the scheduler")
            with acquire_process_lock("enable the scheduler"):
                try:
                    async with app.state.scheduler_status_lock:
                        invalidate_scheduler_status_cache()
                        updated_config = await run_blocking(
                            update_scheduler_settings,
                            current_config_path(),
                            enabled=True,
                        )
                        apply_config(updated_config)
                        status = await run_scheduler_mutation(updated_config, "set_enabled", True)
                        cache_scheduler_status(status)
                except (ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        return status.to_dict()

    @app.post("/api/scheduler/disable")
    async def disable_scheduler() -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("disable the scheduler")
            with acquire_process_lock("disable the scheduler"):
                try:
                    async with app.state.scheduler_status_lock:
                        invalidate_scheduler_status_cache()
                        updated_config = await run_blocking(
                            update_scheduler_settings,
                            current_config_path(),
                            enabled=False,
                        )
                        apply_config(updated_config)
                        status = await run_scheduler_mutation(updated_config, "set_enabled", False)
                        cache_scheduler_status(status)
                except (ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        return status.to_dict()

    @app.get("/api/config/active")
    async def get_active_config() -> dict[str, object]:
        manager = active_config_manager()
        result = await run_blocking(manager.status, current_config(), current_config_path())
        result["doctor_verification_required"] = bool(
            result.get("setup_required") or app.state.doctor_verification_required
        )
        return result

    @app.post("/api/config/role")
    async def switch_active_role(payload: RoleSwitchRequest) -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("switch roles")
            with acquire_process_lock("switch roles"):
                try:
                    async with app.state.scheduler_status_lock:
                        scheduler_config = current_config()
                        scheduler_status, scheduler_unregistered = await scheduler_status_and_unregister_if_needed(
                            scheduler_config
                        )
                        cache_scheduler_status(scheduler_status)
                        manager = active_config_manager()
                        selection = await run_blocking(manager.switch_role, payload.role)
                        apply_config(selection.config, selection.config_path)
                        app.state.doctor_verification_required = True
                    result = await run_blocking(manager.status, selection.config, selection.config_path)
                except (ActiveConfigError, ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                result["scheduler_unregistered"] = scheduler_unregistered
                result["doctor_verification_required"] = True
                result["restart_recommended"] = False
                return result

    @app.post("/api/config/active/reset")
    async def reset_active_config() -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("reset the active config")
            with acquire_process_lock("reset the active config"):
                try:
                    async with app.state.scheduler_status_lock:
                        scheduler_config = current_config()
                        scheduler_status, scheduler_unregistered = await scheduler_status_and_unregister_if_needed(
                            scheduler_config
                        )
                        cache_scheduler_status(scheduler_status)
                        manager = active_config_manager()
                        result = await run_blocking(manager.reset)
                        app.state.doctor_verification_required = True
                except (ActiveConfigError, ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                result["scheduler_unregistered"] = scheduler_unregistered
                result["doctor_verification_required"] = True
                result["restart_recommended"] = True
                result["role"] = scheduler_config.role
                return result

    @app.post("/api/config/setup")
    async def save_setup(payload: SetupRequest) -> dict[str, object]:
        async with app.state.operation_gate:
            reject_if_job_active("save setup")
            with acquire_process_lock("save setup"):
                try:
                    async with app.state.scheduler_status_lock:
                        scheduler_config = current_config()
                        scheduler_status, scheduler_unregistered = await scheduler_status_and_unregister_if_needed(
                            scheduler_config
                        )
                        cache_scheduler_status(scheduler_status)
                        values = payload.model_dump(exclude_none=True)
                        manager = active_config_manager()
                        selection = await run_blocking(manager.save_setup, values)
                        apply_config(selection.config, selection.config_path)
                        app.state.doctor_verification_required = True

                    cfg = selection.config
                    validation_path = cfg.source_root if cfg.role == "uploader" else cfg.download_root
                    path_validation = (
                        await run_blocking(
                            _validate_setup_path,
                            cfg.role,
                            validation_path,
                            cfg.source_profile,
                        )
                        if validation_path is not None
                        else {"role": cfg.role, "status": "error", "message": "path is not configured"}
                    )
                    result = await run_blocking(manager.status, cfg, selection.config_path)
                except (ActiveConfigError, ConfigError, SchedulerError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

                result.update(
                    {
                        "scheduler_unregistered": scheduler_unregistered,
                        "doctor_verification_required": True,
                        "restart_recommended": False,
                        "path_validation": path_validation,
                    }
                )
                return result

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        cfg = current_config()
        active_status = active_config_manager().status(cfg, current_config_path())
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {
                "role": cfg.role,
                "pc_id": cfg.pc_id,
                "host": cfg.web.host,
                "port": port,
                "url": build_url(cfg.web.host, port),
                "config_path": str(current_config_path()),
                "state_dir": str(cfg.state_dir),
                "source_root": str(cfg.source_root) if cfg.source_root else "-",
                "download_root": str(cfg.download_root) if cfg.download_root else "-",
                "drive_root_folder_id": cfg.drive_root_folder_id,
                "source_profile": cfg.source_profile if cfg.role == "uploader" else "-",
                "group_name": cfg.group_name or "-",
                "machine_id": cfg.machine_id or "-",
                "scheduler_interval_hours": _scheduler_interval_hours(cfg.scheduler.interval_minutes),
                "scheduler_enabled": cfg.scheduler.enabled,
                "task_name": cfg.scheduler.task_name or f"LogCsvGather-{cfg.pc_id}-{cfg.role}",
                "active_config_path": active_status["active_path"],
                "active_config_exists": active_status["active_exists"],
                "available_roles": active_status["available_roles"],
                "setup_required": active_status["setup_required"],
                "doctor_verification_required": bool(
                    active_status["setup_required"] or app.state.doctor_verification_required
                ),
            },
        )

    return app
