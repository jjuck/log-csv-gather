from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from log_csv_gather.config import AppConfig
from log_csv_gather.drive import DriveAdapter, DriveFile
from log_csv_gather.hash_utils import md5_file, md5_prefix
from log_csv_gather.field_status import sync_uploader_statuses
from log_csv_gather.merge import PARTS_DIR_NAME, merge_date_dir, merge_needed
from log_csv_gather.scanner import (
    REPLACEABLE_LOG_TYPES,
    UploadCandidate,
    DAILY_SOURCE_UTC_OFFSET,
    UploadScanReport,
    expected_source_folders,
    scan_upload_report,
)
from log_csv_gather.state import DownloadRecord, ExcelNotice, StateRepository, UploadRecord

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]
# 조각 파일 이름 끝부분: _HHMMSS.csv (첫 데이터 행 시각)
CHUNK_SUFFIX_RE = re.compile(r"_(\d{6})\.csv")

PERMANENT_DRIVE_ERROR_MARKERS = (
    "accessNotConfigured",
    "storageQuotaExceeded",
    "insufficientFilePermissions",
    "invalid_grant",
    "notFound",
    "File not found",
    "Google OAuth credentials file not found",
)


@dataclass(frozen=True)
class RunSummary:
    processed_count: int = 0
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    conflict_count: int = 0
    current_day_deferred_count: int = 0
    unstable_deferred_count: int = 0
    invalid_name_count: int = 0
    invalid_content_count: int = 0
    legacy_ignored_count: int = 0
    last_error: str | None = None

    def as_status(self, config: AppConfig, role: str, now: datetime) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pc_id": config.pc_id,
            "role": role,
            "last_run_at": now.isoformat(),
            "last_success_at": now.isoformat() if self.failed_count == 0 else None,
            "processed_count": self.processed_count,
            "success_count": self.success_count,
            "skipped_count": self.skipped_count,
            "failed_count": self.failed_count,
            "conflict_count": self.conflict_count,
            "current_day_deferred_count": self.current_day_deferred_count,
            "unstable_deferred_count": self.unstable_deferred_count,
            "invalid_name_count": self.invalid_name_count,
            "invalid_content_count": self.invalid_content_count,
            "legacy_ignored_count": self.legacy_ignored_count,
            "last_error": self.last_error,
        }
        if role == "uploader":
            data["source_profile"] = config.source_profile
            # 관리 PC가 "늦음"을 판단할 때 쓰는 예정 실행 간격.
            data["scheduler_interval_minutes"] = config.scheduler.interval_minutes
        if config.group_name:
            data["group_name"] = config.group_name
        if config.machine_id:
            data["machine_id"] = config.machine_id
        return data

    def add_success(self) -> "RunSummary":
        return _copy_summary(self, processed_count=self.processed_count + 1, success_count=self.success_count + 1)

    def add_skip(self) -> "RunSummary":
        return _copy_summary(self, skipped_count=self.skipped_count + 1)

    def add_failure(self, error: str) -> "RunSummary":
        return _copy_summary(
            self,
            processed_count=self.processed_count + 1,
            failed_count=self.failed_count + 1,
            last_error=error,
        )

    def add_conflict(self, error: str) -> "RunSummary":
        return _copy_summary(
            self,
            processed_count=self.processed_count + 1,
            conflict_count=self.conflict_count + 1,
            last_error=error,
        )

    def replace_failure_with_success(self) -> "RunSummary":
        failed_count = max(0, self.failed_count - 1)
        return _copy_summary(
            self,
            success_count=self.success_count + 1,
            failed_count=failed_count,
            last_error=None if failed_count == 0 else self.last_error,
        )

    def replace_failure_with_conflict(self, error: str) -> "RunSummary":
        return _copy_summary(
            self,
            failed_count=max(0, self.failed_count - 1),
            conflict_count=self.conflict_count + 1,
            last_error=error,
        )

    def keep_retry_failure(self, error: str) -> "RunSummary":
        return _copy_summary(self, last_error=error)


@dataclass(frozen=True)
class DoctorResult:
    checks: dict[str, str]
    last_error: str | None = None
    details: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return all(value in {"ok", "warning"} for value in self.checks.values())

    def as_status(self, config: AppConfig, now: datetime) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pc_id": config.pc_id,
            "role": config.role,
            "last_run_at": now.isoformat(),
            "ok": self.ok,
            "checks": self.checks,
            "last_error": self.last_error,
        }
        if config.role == "uploader":
            data["source_profile"] = config.source_profile
        if self.details:
            data["details"] = self.details
        return data

    def as_line(self) -> str:
        checks = " ".join(f"{name}={value}" for name, value in self.checks.items())
        if self.last_error:
            return f"doctor: {checks}\nerror: {self.last_error}"
        return f"doctor: {checks}"


@dataclass(frozen=True)
class _UploadRetryItem:
    candidate: Any
    content_hash: str


@dataclass(frozen=True)
class _DownloadRetryItem:
    drive_file: DriveFile
    parsed: dict[str, str]
    local_path: Path


def run_upload(
    config: AppConfig,
    drive: DriveAdapter,
    repo: StateRepository,
    now: datetime | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_every: int | None = None,
    retry_wait_seconds: int = 10,
) -> RunSummary:
    now = now or datetime.now(timezone.utc)
    summary = RunSummary()
    try:
        scan_report = scan_upload_report(config, now=now)
    except Exception as exc:
        error = str(exc)
        logger.exception("upload scan failed")
        summary = summary.add_failure(error)
        _safe_upsert_json(drive, f"status/uploaders/{config.pc_id}.json", summary.as_status(config, "uploader", now))
        return summary
    summary = _summary_with_scan_report(summary, scan_report)
    if config.source_profile == "legacy_summary":
        _record_excel_notices(repo, scan_report, now)
    if config.source_profile != "legacy_summary":
        _emit_upload_scan_report("upload scan", scan_report, summary, progress_callback)
    candidates = scan_report.candidates
    total = len(candidates)
    progress_every = config.progress_every if progress_every is None else progress_every
    retry_items: list[_UploadRetryItem] = []
    logger.info("upload scan found %s candidate(s)", total)
    for index, candidate in enumerate(candidates, start=1):
        if not repo.should_hash_upload(candidate.drive_path, candidate.source_size, candidate.source_mtime):
            summary = summary.add_skip()
            logger.info("upload skipped unchanged metadata %s", candidate.drive_path)
            _emit_progress("upload", index, total, summary, progress_callback, progress_every)
            continue
        try:
            content_hash = md5_file(candidate.source_path)
        except OSError as exc:
            error = f"failed to read source file {candidate.source_path}: {_exception_summary(exc)}"
            summary = summary.add_failure(error)
            logger.warning(error)
            _emit_progress("upload", index, total, summary, progress_callback, progress_every)
            continue
        if not _candidate_source_is_unchanged(candidate):
            summary = summary.add_skip()
            logger.warning("upload deferred because source changed during scan %s", candidate.source_path)
            _emit_progress("upload", index, total, summary, progress_callback, progress_every)
            continue
        if not repo.should_process_upload(candidate.drive_path, candidate.source_size, content_hash):
            summary = summary.add_skip()
            logger.info("upload skipped %s", candidate.drive_path)
            _emit_progress("upload", index, total, summary, progress_callback, progress_every)
            continue
        try:
            existing = drive.find_file(candidate.drive_path)
            if existing:
                if _same_drive_content(existing, candidate.source_size, content_hash):
                    repo.upsert_upload(_upload_record(candidate, existing, content_hash, "uploaded", now))
                    summary = summary.add_success()
                    logger.info("upload already present %s", candidate.drive_path)
                elif _may_update_drive_file(candidate, existing):
                    updated = drive.update_file(existing.id, candidate.source_path, candidate.drive_path)
                    repo.upsert_upload(_upload_record(candidate, updated, content_hash, "uploaded", now))
                    summary = summary.add_success()
                    logger.info(
                        "upload updated grown file %s (%s -> %s bytes)",
                        candidate.drive_path,
                        existing.size,
                        candidate.source_size,
                    )
                else:
                    error = f"Drive conflict at {candidate.drive_path}"
                    repo.upsert_upload(_upload_record(candidate, existing, content_hash, "conflict", now, error))
                    summary = summary.add_conflict(error)
                    logger.warning(error)
                _emit_progress("upload", index, total, summary, progress_callback, progress_every)
                continue
            uploaded = drive.upload_file(candidate.source_path, candidate.drive_path)
            repo.upsert_upload(_upload_record(candidate, uploaded, content_hash, "uploaded", now))
            summary = summary.add_success()
            logger.info("upload completed %s", candidate.drive_path)
        except Exception as exc:  # pragma: no cover - exercised by integration failures
            error = str(exc)
            repo.upsert_upload(_upload_record(candidate, None, content_hash, "failed", now, error))
            summary = summary.add_failure(error)
            _emit_progress("upload", index, total, summary, progress_callback, progress_every)
            if is_permanent_drive_error(exc):
                logger.exception("upload failed for %s", candidate.source_path)
                logger.error("stopping upload after permanent Drive error: %s", error)
                break
            _log_retryable_transfer_failure("upload", candidate.source_path, exc)
            retry_items.append(_UploadRetryItem(candidate, content_hash))
            continue
        _emit_progress("upload", index, total, summary, progress_callback, progress_every)
    if retry_items:
        _emit_retry_wait("upload", len(retry_items), summary, progress_callback, retry_wait_seconds)
        if retry_wait_seconds > 0:
            time.sleep(retry_wait_seconds)
        for retry_index, retry_item in enumerate(retry_items, start=1):
            summary = _retry_upload_item(config, drive, repo, retry_item, summary, now)
            _emit_progress("upload retry", retry_index, len(retry_items), summary, progress_callback, 1)
    _safe_upsert_json(drive, f"status/uploaders/{config.pc_id}.json", summary.as_status(config, "uploader", now))
    return summary


def _record_excel_notices(repo: StateRepository, scan_report: Any, now: datetime) -> None:
    """엑셀로 저장된 흔적이 있는 원본을 대시보드 알림 목록에 맞추고, 예전 이름의 보류 기록을 정리한다."""
    try:
        notices = [
            ExcelNotice(
                source_path=str(candidate.source_path),
                drive_path=candidate.drive_path,
                log_type=candidate.log_type,
                machine_id=candidate.machine_id,
                target_date_yymmdd=candidate.target_date_yymmdd,
                excel_rows=candidate.excel_rows,
                detected_at=now.isoformat(),
            )
            for candidate in scan_report.candidates
            if candidate.excel_rows
        ]
        for notice in notices:
            logger.info("excel-saved source detected %s (%s excel rows)", notice.source_path, notice.excel_rows)
        repo.sync_excel_notices(notices)
        retired = repo.retire_legacy_conflicts()
        if retired:
            logger.info("removed %s legacy upload conflict record(s)", retired)
    except Exception:  # pragma: no cover - 알림 기록 실패가 업로드를 막지 않게 한다
        logger.exception("failed to record excel notices")


def run_upload_dry_run(
    config: AppConfig,
    repo: StateRepository,
    now: datetime | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_every: int | None = None,
) -> RunSummary:
    now = now or datetime.now(timezone.utc)
    summary = RunSummary()
    scan_report = scan_upload_report(config, now=now)
    summary = _summary_with_scan_report(summary, scan_report)
    if config.source_profile != "legacy_summary":
        _emit_upload_scan_report("upload dry-run scan", scan_report, summary, progress_callback)
    candidates = scan_report.candidates
    total = len(candidates)
    progress_every = config.progress_every if progress_every is None else progress_every
    logger.info("upload dry-run scan found %s candidate(s)", total)
    for index, candidate in enumerate(candidates, start=1):
        if not repo.should_hash_upload(candidate.drive_path, candidate.source_size, candidate.source_mtime):
            summary = summary.add_skip()
            logger.info("upload dry-run skipped unchanged metadata %s", candidate.drive_path)
            _emit_progress("upload dry-run", index, total, summary, progress_callback, progress_every)
            continue
        try:
            content_hash = md5_file(candidate.source_path)
        except OSError as exc:
            error = f"failed to read source file {candidate.source_path}: {_exception_summary(exc)}"
            summary = summary.add_failure(error)
            logger.warning(error)
            _emit_progress("upload dry-run", index, total, summary, progress_callback, progress_every)
            continue
        if not _candidate_source_is_unchanged(candidate):
            summary = summary.add_skip()
            logger.warning("upload dry-run deferred because source changed during scan %s", candidate.source_path)
            _emit_progress("upload dry-run", index, total, summary, progress_callback, progress_every)
            continue
        if repo.should_process_upload(candidate.drive_path, candidate.source_size, content_hash):
            summary = _copy_summary(summary, processed_count=summary.processed_count + 1)
            logger.info("upload dry-run would process %s", candidate.drive_path)
        else:
            summary = summary.add_skip()
            logger.info("upload dry-run skipped %s", candidate.drive_path)
        _emit_progress("upload dry-run", index, total, summary, progress_callback, progress_every)
    return summary


def run_download(
    config: AppConfig,
    drive: DriveAdapter,
    repo: StateRepository,
    now: datetime | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_every: int | None = None,
    retry_wait_seconds: int = 10,
) -> RunSummary:
    now = now or datetime.now(timezone.utc)
    summary = RunSummary()
    local_error = _download_root_error(config)
    if local_error:
        logger.error("download root check failed: %s", local_error)
        summary = summary.add_failure(local_error)
        _safe_upsert_json(drive, f"status/downloaders/{config.pc_id}.json", summary.as_status(config, "downloader", now))
        return summary
    try:
        drive_files = [
            drive_file
            for drive_file in drive.list_files("logs/")
            if (parsed := parse_drive_log_path(drive_file.path)) is not None and _matches_download_filters(config, parsed)
        ]
    except Exception as exc:  # pragma: no cover - exercised by integration failures
        error = str(exc)
        logger.exception("download listing failed")
        summary = summary.add_failure(error)
        _safe_upsert_json(drive, f"status/downloaders/{config.pc_id}.json", summary.as_status(config, "downloader", now))
        return summary

    total = len(drive_files)
    progress_every = config.progress_every if progress_every is None else progress_every
    retry_items: list[_DownloadRetryItem] = []
    logger.info("download scan found %s candidate(s)", total)
    for index, drive_file in enumerate(drive_files, start=1):
        parsed = parse_drive_log_path(drive_file.path)
        if parsed is None:
            continue
        local_path = _download_local_path(config, parsed)
        if local_path.exists() and not repo.should_process_download(
            drive_file.id, drive_file.size, drive_file.md5_checksum
        ):
            summary = summary.add_skip()
            logger.info("download skipped %s", drive_file.path)
            _emit_progress("download", index, total, summary, progress_callback, progress_every)
            continue
        try:
            if local_path.exists():
                local_hash = md5_file(local_path)
                local_size = local_path.stat().st_size
                if local_size == drive_file.size and local_hash == drive_file.md5_checksum:
                    repo.upsert_download(_download_record(drive_file, local_path, parsed, "downloaded", now))
                    summary = summary.add_success()
                    logger.info("download already present %s", local_path)
                elif _may_refresh_local_copy(parsed, local_size, drive_file):
                    downloaded = drive.download_file(drive_file.id, local_path)
                    repo.upsert_download(
                        _download_record(drive_file, local_path, parsed, "downloaded", now, drive_file=downloaded)
                    )
                    summary = summary.add_success()
                    logger.info(
                        "download refreshed grown file %s (%s -> %s bytes)", local_path, local_size, drive_file.size
                    )
                else:
                    error = f"Local conflict at {local_path}"
                    repo.upsert_download(_download_record(drive_file, local_path, parsed, "conflict", now, error))
                    summary = summary.add_conflict(error)
                    logger.warning(error)
                _emit_progress("download", index, total, summary, progress_callback, progress_every)
                continue
            downloaded = drive.download_file(drive_file.id, local_path)
            repo.upsert_download(_download_record(drive_file, local_path, parsed, "downloaded", now, drive_file=downloaded))
            summary = summary.add_success()
            logger.info("download completed %s", local_path)
        except Exception as exc:  # pragma: no cover - exercised by integration failures
            error = str(exc)
            repo.upsert_download(_download_record(drive_file, local_path, parsed, "failed", now, error))
            summary = summary.add_failure(error)
            _emit_progress("download", index, total, summary, progress_callback, progress_every)
            if is_permanent_drive_error(exc):
                logger.exception("download failed for %s", drive_file.path)
                logger.error("stopping download after permanent Drive error: %s", error)
                break
            _log_retryable_transfer_failure("download", drive_file.path, exc)
            retry_items.append(_DownloadRetryItem(drive_file, parsed, local_path))
            continue
        _emit_progress("download", index, total, summary, progress_callback, progress_every)
    if retry_items:
        _emit_retry_wait("download", len(retry_items), summary, progress_callback, retry_wait_seconds)
        if retry_wait_seconds > 0:
            time.sleep(retry_wait_seconds)
        for retry_index, retry_item in enumerate(retry_items, start=1):
            summary = _retry_download_item(config, drive, repo, retry_item, summary, now)
            _emit_progress("download retry", retry_index, len(retry_items), summary, progress_callback, 1)
    merged_count = _merge_downloaded_chunks(config, drive_files)
    if merged_count:
        logger.info("download merged %s daily file(s) from parts", merged_count)
    try:
        synced = sync_uploader_statuses(config.state_dir, drive, now)
        logger.info("download collected %s field PC status file(s)", synced)
    except Exception as exc:  # 상태 모으기는 부가 기능이라 실패해도 다운로드 결과는 그대로 둔다.
        logger.warning("field PC status sync failed: %s", _exception_summary(exc))
    _safe_upsert_json(drive, f"status/downloaders/{config.pc_id}.json", summary.as_status(config, "downloader", now))
    return summary


def run_download_dry_run(
    config: AppConfig,
    drive: DriveAdapter,
    repo: StateRepository,
    now: datetime | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_every: int | None = None,
) -> RunSummary:
    now = now or datetime.now(timezone.utc)
    summary = RunSummary()
    try:
        drive_files = [
            drive_file
            for drive_file in drive.list_files("logs/")
            if (parsed := parse_drive_log_path(drive_file.path)) is not None and _matches_download_filters(config, parsed)
        ]
    except Exception as exc:  # pragma: no cover - exercised by integration failures
        error = str(exc)
        logger.exception("download dry-run listing failed")
        return summary.add_failure(error)

    total = len(drive_files)
    progress_every = config.progress_every if progress_every is None else progress_every
    logger.info("download dry-run scan found %s candidate(s)", total)
    for index, drive_file in enumerate(drive_files, start=1):
        parsed = parse_drive_log_path(drive_file.path)
        if parsed is None:
            continue
        if not repo.should_process_download(drive_file.id, drive_file.size, drive_file.md5_checksum):
            summary = summary.add_skip()
            logger.info("download dry-run skipped %s", drive_file.path)
            _emit_progress("download dry-run", index, total, summary, progress_callback, progress_every)
            continue
        local_path = _download_local_path(config, parsed)
        if local_path.exists():
            local_hash = md5_file(local_path)
            if local_path.stat().st_size == drive_file.size and local_hash == drive_file.md5_checksum:
                summary = summary.add_skip()
                logger.info("download dry-run local file already present %s", local_path)
            elif _may_refresh_local_copy(parsed, local_path.stat().st_size, drive_file):
                summary = _copy_summary(summary, processed_count=summary.processed_count + 1)
                logger.info("download dry-run would refresh grown file %s", drive_file.path)
            else:
                error = f"Local conflict at {local_path}"
                summary = summary.add_conflict(error)
                logger.warning(error)
        else:
            summary = _copy_summary(summary, processed_count=summary.processed_count + 1)
            logger.info("download dry-run would process %s", drive_file.path)
        _emit_progress("download dry-run", index, total, summary, progress_callback, progress_every)
    return summary


def run_doctor(
    config: AppConfig,
    drive: DriveAdapter,
    now: datetime | None = None,
    local_timezone_offset: timedelta | None = None,
) -> DoctorResult:
    now = now or datetime.now(timezone.utc)
    checks: dict[str, str] = {"config": "ok", "auth": "ok"}
    details: dict[str, Any] = {}
    try:
        config.validate()
    except Exception as exc:
        return DoctorResult({"config": "failed"}, str(exc))

    if local_timezone_offset is None:
        local_timezone_offset = datetime.now().astimezone().utcoffset()
    local_checks, local_details = _doctor_local_checks(config, now, local_timezone_offset)
    checks.update(local_checks)
    details.update(local_details)

    try:
        drive.probe_root_folder()
        checks["drive_root"] = "ok"
    except Exception as exc:
        error = str(exc)
        checks["drive_root"] = "failed"
        checks["write_status"] = "skipped"
        return DoctorResult(checks, error, details or None)

    result = DoctorResult({**checks, "write_status": "ok"}, details=details or None)
    try:
        drive.upsert_json(f"status/doctor/{config.pc_id}.json", result.as_status(config, now))
    except Exception as exc:
        error = str(exc)
        logger.warning("doctor status write failed: %s", error)
        result = DoctorResult({**checks, "write_status": "failed"}, error, details or None)
    return result


def parse_drive_log_path(drive_path: str) -> dict[str, str] | None:
    parts = drive_path.split("/")
    if len(parts) != 6 or parts[0] != "logs":
        return None
    _, group_name, log_type, machine_id, target_date_yymmdd, filename = parts
    base = f"{target_date_yymmdd}_{log_type}"
    if filename == f"{base}.csv":
        chunk_start = ""
    else:
        match = CHUNK_SUFFIX_RE.fullmatch(filename[len(base):]) if filename.startswith(base) else None
        if match is None:
            return None
        chunk_start = match.group(1)
    return {
        "group_name": group_name,
        "log_type": log_type,
        "machine_id": machine_id,
        "target_date_yymmdd": target_date_yymmdd,
        "filename": filename,
        "chunk_start": chunk_start,
        "daily_filename": f"{base}.csv",
    }


def _doctor_local_checks(
    config: AppConfig,
    now: datetime,
    local_timezone_offset: timedelta | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    if config.role == "uploader":
        return _doctor_uploader_local_checks(config, now, local_timezone_offset)
    if config.role == "downloader":
        return _doctor_downloader_local_checks(config)
    return {}, {}


def _doctor_uploader_local_checks(
    config: AppConfig,
    now: datetime,
    local_timezone_offset: timedelta | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    checks: dict[str, str] = {}
    details: dict[str, Any] = {}
    if config.source_profile != "legacy_summary":
        expected_offset = DAILY_SOURCE_UTC_OFFSET
        timezone_ok = local_timezone_offset == expected_offset
        checks["source_timezone"] = "ok" if timezone_ok else "failed"
        details["source_timezone"] = {
            "expected_utc_offset": "+07:00",
            "actual_utc_offset": _format_utc_offset(local_timezone_offset),
            "message": (
                "Windows time zone matches Vietnam time"
                if timezone_ok
                else "Set the uploader PC Windows time zone to Vietnam time (ICT, UTC+07:00)"
            ),
        }
    source_root = config.source_root
    expected = expected_source_folders(config)
    if source_root is None or not source_root.is_dir():
        checks["source_root"] = "failed"
        checks["source_folders"] = "failed"
        details["source_folders"] = {
            "expected": expected,
            "found": [],
            "missing": expected,
            "found_count": 0,
        }
        return checks, details

    found = [name for name in expected if (source_root / name).is_dir()]
    missing = [name for name in expected if name not in found]
    checks["source_root"] = "ok"
    if len(found) == len(expected):
        checks["source_folders"] = "ok"
    elif config.source_profile == "legacy_summary" and not found:
        checks["source_folders"] = "failed"
    else:
        checks["source_folders"] = "warning"
    details["source_folders"] = {
        "source_profile": config.source_profile,
        "expected": expected,
        "found": found,
        "missing": missing,
        "found_count": len(found),
    }
    scan_report = scan_upload_report(config, now=now)
    matching_count = len(scan_report.candidates) + scan_report.current_day + scan_report.unstable
    checks["source_files"] = (
        "warning"
        if scan_report.invalid_name or scan_report.invalid_content or matching_count == 0
        else "ok"
    )
    details["source_scan"] = {
        "ready": len(scan_report.candidates),
        "current_day_deferred": scan_report.current_day,
        "unstable_deferred": scan_report.unstable,
        "invalid_name": scan_report.invalid_name,
        "invalid_content": scan_report.invalid_content,
        "legacy_ignored": scan_report.legacy_ignored,
    }
    return checks, details


def _format_utc_offset(offset: timedelta | None) -> str | None:
    if offset is None:
        return None
    total_minutes = int(offset.total_seconds() / 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def _doctor_downloader_local_checks(config: AppConfig) -> tuple[dict[str, str], dict[str, Any]]:
    if config.download_root is None:
        return {"download_root": "failed"}, {"download_root": {"message": "download_root is required"}}
    root = config.download_root
    if root.exists() and not root.is_dir():
        return {
            "download_root": "failed",
        }, {
            "download_root": {
                "path": str(root),
                "message": "download root exists but is not a folder",
            }
        }
    if root.exists():
        writable = _directory_is_writable(root)
        return {
            "download_root": "ok" if writable else "failed",
        }, {
            "download_root": {
                "path": str(root),
                "exists": True,
                "writable": writable,
            }
        }

    parent = _nearest_existing_parent(root)
    can_create = bool(parent and os.access(parent, os.W_OK))
    return {
        "download_root": "ok" if can_create else "failed",
    }, {
        "download_root": {
            "path": str(root),
            "exists": False,
            "can_create": can_create,
            "existing_parent": str(parent) if parent else None,
        }
    }


def _directory_is_writable(path: Path) -> bool:
    probe = path / ".log_csv_gather_doctor.tmp"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _same_drive_content(drive_file: DriveFile, source_size: int, content_hash: str) -> bool:
    return drive_file.size == source_size and drive_file.md5_checksum == content_hash


def _source_appended_to_drive(drive_file: DriveFile, source_path: Path, source_size: int) -> bool:
    """검사기 로그는 뒤에 행이 추가되기만 하므로, 원본이 Drive 사본 뒤에 이어 붙은 경우만 갱신한다.

    크기만 보면, 작업자가 폴더 이름을 바꿔 새로 쌓인 다른 파일이 더 커졌을 때 Drive의 앞 구간을 덮어쓰게 된다.
    그래서 원본 앞부분(Drive 크기만큼)의 md5가 Drive 파일 md5와 같을 때만 갱신하고, 아니면 conflict로 남긴다.
    """
    if source_size <= drive_file.size or not drive_file.md5_checksum:
        return False
    try:
        return md5_prefix(source_path, drive_file.size) == drive_file.md5_checksum
    except OSError:
        return False


def _may_update_drive_file(candidate: UploadCandidate, existing: DriveFile) -> bool:
    """내용이 다른 Drive 파일을 원본으로 갱신해도 되는가. 파생 파일(XYZ)은 통째로 다시 쓰이므로 항상 허용한다."""
    if candidate.log_type in REPLACEABLE_LOG_TYPES:
        return True
    return _source_appended_to_drive(existing, candidate.source_path, candidate.source_size)


def _may_refresh_local_copy(parsed: dict[str, str | None], local_size: int, drive_file: DriveFile) -> bool:
    """내용이 다른 로컬 사본을 Drive 파일로 다시 받아도 되는가. 파생 파일(XYZ)은 줄어들 수도 있어 항상 허용한다."""
    if parsed.get("log_type") in REPLACEABLE_LOG_TYPES:
        return True
    return _local_is_older_copy(local_size, drive_file)


def _local_is_older_copy(local_size: int, drive_file: DriveFile) -> bool:
    """다운로드 쪽 대응 규칙: 로컬 사본이 Drive 파일보다 작으면 이전에 받은 잘린 사본으로 보고 다시 받는다."""
    return local_size < drive_file.size


def _candidate_source_is_unchanged(candidate: Any) -> bool:
    try:
        stat = candidate.source_path.stat()
    except OSError:
        return False
    return stat.st_size == candidate.source_size and stat.st_mtime == candidate.source_mtime


def _retry_upload_item(
    config: AppConfig,
    drive: DriveAdapter,
    repo: StateRepository,
    item: _UploadRetryItem,
    summary: RunSummary,
    now: datetime,
) -> RunSummary:
    candidate = item.candidate
    try:
        if not _candidate_source_is_unchanged(candidate):
            error = f"source changed before upload retry: {candidate.source_path}"
            repo.upsert_upload(_upload_record(candidate, None, item.content_hash, "failed", now, error))
            logger.warning(error)
            return summary.keep_retry_failure(error)
        existing = drive.find_file(candidate.drive_path)
        if existing:
            if _same_drive_content(existing, candidate.source_size, item.content_hash):
                repo.upsert_upload(_upload_record(candidate, existing, item.content_hash, "uploaded", now))
                logger.info("upload retry already present %s", candidate.drive_path)
                return summary.replace_failure_with_success()
            if _may_update_drive_file(candidate, existing):
                updated = drive.update_file(existing.id, candidate.source_path, candidate.drive_path)
                repo.upsert_upload(_upload_record(candidate, updated, item.content_hash, "uploaded", now))
                logger.info("upload retry updated grown file %s", candidate.drive_path)
                return summary.replace_failure_with_success()
            error = f"Drive conflict at {candidate.drive_path}"
            repo.upsert_upload(_upload_record(candidate, existing, item.content_hash, "conflict", now, error))
            logger.warning(error)
            return summary.replace_failure_with_conflict(error)
        uploaded = drive.upload_file(candidate.source_path, candidate.drive_path)
        repo.upsert_upload(_upload_record(candidate, uploaded, item.content_hash, "uploaded", now))
        logger.info("upload retry completed %s", candidate.drive_path)
        return summary.replace_failure_with_success()
    except Exception as exc:  # pragma: no cover - exercised by integration failures
        error = str(exc)
        _log_final_transfer_failure("upload retry", candidate.source_path, exc)
        repo.upsert_upload(_upload_record(candidate, None, item.content_hash, "failed", now, error))
        return summary.keep_retry_failure(error)


def _retry_download_item(
    config: AppConfig,
    drive: DriveAdapter,
    repo: StateRepository,
    item: _DownloadRetryItem,
    summary: RunSummary,
    now: datetime,
) -> RunSummary:
    try:
        if item.local_path.exists():
            local_hash = md5_file(item.local_path)
            if item.local_path.stat().st_size == item.drive_file.size and local_hash == item.drive_file.md5_checksum:
                repo.upsert_download(_download_record(item.drive_file, item.local_path, item.parsed, "downloaded", now))
                logger.info("download retry already present %s", item.local_path)
                return summary.replace_failure_with_success()
            if not _may_refresh_local_copy(item.parsed, item.local_path.stat().st_size, item.drive_file):
                error = f"Local conflict at {item.local_path}"
                repo.upsert_download(
                    _download_record(item.drive_file, item.local_path, item.parsed, "conflict", now, error)
                )
                logger.warning(error)
                return summary.replace_failure_with_conflict(error)
        downloaded = drive.download_file(item.drive_file.id, item.local_path)
        repo.upsert_download(_download_record(item.drive_file, item.local_path, item.parsed, "downloaded", now, drive_file=downloaded))
        logger.info("download retry completed %s", item.local_path)
        return summary.replace_failure_with_success()
    except Exception as exc:  # pragma: no cover - exercised by integration failures
        error = str(exc)
        _log_final_transfer_failure("download retry", item.drive_file.path, exc)
        repo.upsert_download(_download_record(item.drive_file, item.local_path, item.parsed, "failed", now, error))
        return summary.keep_retry_failure(error)


def _upload_record(
    candidate: Any,
    drive_file: DriveFile | None,
    content_hash: str,
    status: str,
    now: datetime,
    last_error: str | None = None,
) -> UploadRecord:
    return UploadRecord(
        source_path=str(candidate.source_path),
        drive_file_id=drive_file.id if drive_file else None,
        drive_path=candidate.drive_path,
        group_name=candidate.group_name,
        log_type=candidate.log_type,
        machine_id=candidate.machine_id,
        source_date_yyyymmdd=candidate.source_date_yyyymmdd,
        target_date_yymmdd=candidate.target_date_yymmdd,
        source_size=candidate.source_size,
        source_mtime=candidate.source_mtime,
        content_hash=content_hash,
        status=status,
        uploaded_at=now.isoformat() if status == "uploaded" else None,
        last_attempt_at=now.isoformat(),
        last_error=last_error,
    )


def _download_record(
    source_drive_file: DriveFile,
    local_path: Path,
    parsed: dict[str, str],
    status: str,
    now: datetime,
    last_error: str | None = None,
    drive_file: DriveFile | None = None,
) -> DownloadRecord:
    item = drive_file or source_drive_file
    return DownloadRecord(
        drive_file_id=source_drive_file.id,
        drive_path=source_drive_file.path,
        local_path=str(local_path),
        group_name=parsed["group_name"],
        log_type=parsed["log_type"],
        machine_id=parsed["machine_id"],
        target_date_yymmdd=parsed["target_date_yymmdd"],
        drive_size=item.size,
        drive_mtime=item.modified_time,
        content_hash=item.md5_checksum,
        status=status,
        downloaded_at=now.isoformat() if status == "downloaded" else None,
        last_attempt_at=now.isoformat(),
        last_error=last_error,
    )


def _matches_download_filters(config: AppConfig, parsed: dict[str, str]) -> bool:
    return (
        (not config.include_groups or parsed["group_name"] in config.include_groups)
        and (not config.include_log_types or parsed["log_type"] in config.include_log_types)
        and (not config.include_machines or parsed["machine_id"] in config.include_machines)
    )


def _download_local_path(config: AppConfig, parsed: dict[str, str]) -> Path:
    if config.download_root is None:
        raise ValueError("download_root is required")
    date_dir = _download_date_dir(config, parsed)
    if parsed.get("chunk_start"):
        return date_dir / PARTS_DIR_NAME / parsed["filename"]
    if (date_dir / PARTS_DIR_NAME).is_dir():
        # 이 날짜가 이미 조각으로 합쳐지고 있으면, 예전 이름의 하루치 파일도 조각처럼 받아 합본에 넣는다.
        return date_dir / PARTS_DIR_NAME / parsed["filename"]
    return date_dir / parsed["filename"]


def _download_date_dir(config: AppConfig, parsed: dict[str, str]) -> Path:
    if config.download_root is None:
        raise ValueError("download_root is required")
    return (
        config.download_root
        / parsed["group_name"]
        / parsed["log_type"]
        / parsed["machine_id"]
        / parsed["target_date_yymmdd"]
    )


def _merge_downloaded_chunks(config: AppConfig, drive_files: list[DriveFile]) -> int:
    """이번 목록에 조각 파일이 있는 날짜 폴더마다 하루치 합본을 다시 만든다. 만든 합본 수를 돌려준다."""
    date_dirs: dict[Path, str] = {}
    for drive_file in drive_files:
        parsed = parse_drive_log_path(drive_file.path)
        if parsed is None or not parsed.get("chunk_start"):
            continue
        date_dirs[_download_date_dir(config, parsed)] = parsed["daily_filename"]
    merged = 0
    for date_dir, daily_filename in sorted(date_dirs.items()):
        try:
            if not merge_needed(date_dir, daily_filename):
                continue
            result = merge_date_dir(date_dir, daily_filename)
        except OSError as exc:
            logger.warning("merge failed for %s: %s", date_dir, _exception_summary(exc))
            continue
        if result is not None:
            merged += 1
            logger.info(
                "merged %s part(s) into %s (%s rows, %s ~ %s)",
                result.part_count,
                result.output_path,
                result.row_count,
                result.first_time,
                result.last_time,
            )
    return merged


def _download_root_error(config: AppConfig) -> str | None:
    if config.download_root is None:
        return "download_root is required"
    if config.download_root.exists() and not config.download_root.is_dir():
        return f"download_root exists but is not a directory: {config.download_root}"
    if config.download_root.exists():
        return None
    parent = _nearest_existing_parent(config.download_root)
    if parent is None:
        return f"download_root has no existing parent: {config.download_root}"
    if not os.access(parent, os.W_OK):
        return f"download_root parent is not writable: {parent}"
    return None


def _nearest_existing_parent(path: Path) -> Path | None:
    current = path
    while current != current.parent:
        current = current.parent
        if current.exists():
            return current if current.is_dir() else None
    return current if current.exists() and current.is_dir() else None


def _emit_retry_wait(
    name: str,
    retry_count: int,
    summary: RunSummary,
    progress_callback: ProgressCallback | None,
    retry_wait_seconds: int,
) -> None:
    if progress_callback is None:
        return
    message = (
        f"{name}: retrying {retry_count} failed item(s)"
        if retry_wait_seconds <= 0
        else f"{name}: retrying {retry_count} failed item(s) after {retry_wait_seconds}s"
    )
    progress_callback(
        {
            "phase": f"{name} retry wait",
            "current": 0,
            "total": retry_count,
            "success": summary.success_count,
            "skipped": summary.skipped_count,
            "failed": summary.failed_count,
            "conflict": summary.conflict_count,
            "message": message,
            "retry_wait_seconds": retry_wait_seconds,
            "feed": True,
        }
    )


def _emit_upload_scan_report(
    phase: str,
    report: UploadScanReport,
    summary: RunSummary,
    progress_callback: ProgressCallback | None,
) -> None:
    if progress_callback is None:
        return
    ready = len(report.candidates)
    progress_callback(
        {
            "phase": phase,
            "current": 0,
            "total": ready,
            "success": summary.success_count,
            "skipped": summary.skipped_count,
            "failed": summary.failed_count,
            "conflict": summary.conflict_count,
            "message": (
                f"{phase}: ready={ready} current-day-deferred={report.current_day} "
                f"unstable-deferred={report.unstable} invalid-name={report.invalid_name} "
                f"invalid-content={report.invalid_content} "
                f"legacy-ignored={report.legacy_ignored}"
            ),
            "feed": True,
        }
    )


def _log_retryable_transfer_failure(operation: str, path: str | Path, exc: Exception) -> None:
    logger.warning(
        "%s failed for %s; queued for retry: %s",
        operation,
        path,
        _exception_summary(exc),
    )


def _log_final_transfer_failure(operation: str, path: str | Path, exc: Exception) -> None:
    if is_permanent_drive_error(exc):
        logger.exception("%s failed for %s", operation, path)
        return
    logger.error("%s failed for %s: %s", operation, path, _exception_summary(exc))


def _exception_summary(exc: Exception) -> str:
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


def _emit_progress(
    name: str,
    index: int,
    total: int,
    summary: RunSummary,
    progress_callback: ProgressCallback | None,
    progress_every: int,
) -> None:
    if progress_callback is None or progress_every <= 0:
        return
    if index % progress_every != 0 and index != total:
        return
    message = (
        f"{name}: {index}/{total} processed, success={summary.success_count} "
        f"skipped={summary.skipped_count} failed={summary.failed_count} "
        f"conflict={summary.conflict_count}"
    )
    payload: dict[str, Any] = {
        "phase": name,
        "current": index,
        "total": total,
        "success": summary.success_count,
        "skipped": summary.skipped_count,
        "failed": summary.failed_count,
        "conflict": summary.conflict_count,
        "message": message,
    }
    if index == total or index % 10 == 0:
        payload["feed"] = True
    progress_callback(payload)


def _safe_upsert_json(drive: DriveAdapter, drive_path: str, data: dict[str, Any]) -> None:
    try:
        drive.upsert_json(drive_path, data)
        logger.info("status JSON updated %s", drive_path)
    except Exception as exc:  # pragma: no cover - exercised by integration failures
        logger.warning("status JSON update failed for %s: %s", drive_path, exc)


def is_permanent_drive_error(exc: Exception) -> bool:
    text = str(exc)
    return any(marker in text for marker in PERMANENT_DRIVE_ERROR_MARKERS)


def _copy_summary(summary: RunSummary, **changes: Any) -> RunSummary:
    values = {
        "processed_count": summary.processed_count,
        "success_count": summary.success_count,
        "skipped_count": summary.skipped_count,
        "failed_count": summary.failed_count,
        "conflict_count": summary.conflict_count,
        "current_day_deferred_count": summary.current_day_deferred_count,
        "unstable_deferred_count": summary.unstable_deferred_count,
        "invalid_name_count": summary.invalid_name_count,
        "invalid_content_count": summary.invalid_content_count,
        "legacy_ignored_count": summary.legacy_ignored_count,
        "last_error": summary.last_error,
    }
    values.update(changes)
    return RunSummary(**values)


def _summary_with_scan_report(summary: RunSummary, report: UploadScanReport) -> RunSummary:
    return _copy_summary(
        summary,
        current_day_deferred_count=report.current_day,
        unstable_deferred_count=report.unstable,
        invalid_name_count=report.invalid_name,
        invalid_content_count=report.invalid_content,
        legacy_ignored_count=report.legacy_ignored,
    )
