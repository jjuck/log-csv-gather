from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 조각 파일 이름: <yymmdd>_<type>_<HHMMSS>.csv
CHUNK_DRIVE_NAME_RE = re.compile(r"_\d{6}\.csv$")


@dataclass(frozen=True)
class UploadRecord:
    source_path: str
    drive_file_id: str | None
    drive_path: str
    group_name: str
    log_type: str
    machine_id: str
    source_date_yyyymmdd: str
    target_date_yymmdd: str
    source_size: int
    source_mtime: float
    content_hash: str
    status: str
    attempt_count: int = 1
    uploaded_at: str | None = None
    last_attempt_at: str | None = None
    last_error: str | None = None

    def with_status(self, status: str, **changes: object) -> "UploadRecord":
        return replace(self, status=status, **changes)


@dataclass(frozen=True)
class DownloadRecord:
    drive_file_id: str
    drive_path: str
    local_path: str
    group_name: str
    log_type: str
    machine_id: str
    target_date_yymmdd: str
    drive_size: int
    drive_mtime: str
    content_hash: str
    status: str
    attempt_count: int = 1
    downloaded_at: str | None = None
    last_attempt_at: str | None = None
    last_error: str | None = None

    def with_status(self, status: str, **changes: object) -> "DownloadRecord":
        return replace(self, status=status, **changes)


@dataclass(frozen=True)
class ExcelNotice:
    """엑셀로 저장된 흔적이 있는 원본 파일. excel_rows가 확인한 값과 다르면(다시 저장되면) 다시 알린다."""

    source_path: str
    drive_path: str
    log_type: str
    machine_id: str
    target_date_yymmdd: str
    excel_rows: int
    detected_at: str
    acked_excel_rows: int | None = None


@dataclass(frozen=True)
class ActionResult:
    action: str
    status: str
    tone: str
    message: str
    payload: dict[str, Any]
    started_at: str | None = None
    ended_at: str | None = None
    error: str | None = None


class StateRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def upsert_upload(self, record: UploadRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO uploads (
                  source_path, drive_file_id, drive_path, group_name, log_type, machine_id,
                  source_date_yyyymmdd, target_date_yymmdd, source_size, source_mtime,
                  content_hash, status, attempt_count, uploaded_at, last_attempt_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(drive_path) DO UPDATE SET
                  source_path=excluded.source_path,
                  drive_file_id=excluded.drive_file_id,
                  group_name=excluded.group_name,
                  log_type=excluded.log_type,
                  machine_id=excluded.machine_id,
                  source_date_yyyymmdd=excluded.source_date_yyyymmdd,
                  target_date_yymmdd=excluded.target_date_yymmdd,
                  source_size=excluded.source_size,
                  source_mtime=excluded.source_mtime,
                  content_hash=excluded.content_hash,
                  status=excluded.status,
                  attempt_count=uploads.attempt_count + 1,
                  uploaded_at=excluded.uploaded_at,
                  last_attempt_at=excluded.last_attempt_at,
                  last_error=excluded.last_error
                """,
                (
                    record.source_path,
                    record.drive_file_id,
                    record.drive_path,
                    record.group_name,
                    record.log_type,
                    record.machine_id,
                    record.source_date_yyyymmdd,
                    record.target_date_yymmdd,
                    record.source_size,
                    record.source_mtime,
                    record.content_hash,
                    record.status,
                    record.attempt_count,
                    record.uploaded_at,
                    record.last_attempt_at,
                    record.last_error,
                ),
            )

    def upsert_download(self, record: DownloadRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO downloads (
                  drive_file_id, drive_path, local_path, group_name, log_type, machine_id,
                  target_date_yymmdd, drive_size, drive_mtime, content_hash, status,
                  attempt_count, downloaded_at, last_attempt_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(drive_file_id) DO UPDATE SET
                  drive_path=excluded.drive_path,
                  local_path=excluded.local_path,
                  group_name=excluded.group_name,
                  log_type=excluded.log_type,
                  machine_id=excluded.machine_id,
                  target_date_yymmdd=excluded.target_date_yymmdd,
                  drive_size=excluded.drive_size,
                  drive_mtime=excluded.drive_mtime,
                  content_hash=excluded.content_hash,
                  status=excluded.status,
                  attempt_count=downloads.attempt_count + 1,
                  downloaded_at=excluded.downloaded_at,
                  last_attempt_at=excluded.last_attempt_at,
                  last_error=excluded.last_error
                """,
                (
                    record.drive_file_id,
                    record.drive_path,
                    record.local_path,
                    record.group_name,
                    record.log_type,
                    record.machine_id,
                    record.target_date_yymmdd,
                    record.drive_size,
                    record.drive_mtime,
                    record.content_hash,
                    record.status,
                    record.attempt_count,
                    record.downloaded_at,
                    record.last_attempt_at,
                    record.last_error,
                ),
            )

    def get_upload_by_drive_path(self, drive_path: str) -> UploadRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM uploads WHERE drive_path = ?", (drive_path,)).fetchone()
        return self._upload_from_row(row) if row else None

    def get_download_by_drive_file_id(self, drive_file_id: str) -> DownloadRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM downloads WHERE drive_file_id = ?", (drive_file_id,)).fetchone()
        return self._download_from_row(row) if row else None

    def should_process_upload(self, drive_path: str, source_size: int, content_hash: str) -> bool:
        record = self.get_upload_by_drive_path(drive_path)
        if record is None:
            return True
        if record.status in {"failed", "pending", "conflict"}:
            # conflict: 원본이 Drive 사본보다 커졌을 수 있으므로(당일 로그가 계속 쌓이는 경우) 매번 다시 판단한다.
            return True
        if record.status == "uploaded":
            return not (record.source_size == source_size and record.content_hash == content_hash)
        return False

    def should_hash_upload(self, drive_path: str, source_size: int, source_mtime: float) -> bool:
        """Return whether a candidate needs a content hash and Drive lookup."""
        record = self.get_upload_by_drive_path(drive_path)
        if record is None:
            return True
        if record.status in {"failed", "pending", "conflict"}:
            return True
        if record.status == "uploaded":
            return not (
                record.source_size == source_size
                and record.source_mtime == source_mtime
            )
        return False

    def should_process_download(self, drive_file_id: str, drive_size: int, content_hash: str) -> bool:
        record = self.get_download_by_drive_file_id(drive_file_id)
        if record is None:
            return True
        if record.status in {"failed", "pending", "conflict"}:
            # conflict: Drive 파일이 갱신(내용 증가)되어 다시 받아야 할 수 있으므로 매번 다시 판단한다.
            return True
        if record.status == "downloaded":
            return not (record.drive_size == drive_size and record.content_hash == content_hash)
        return False

    def count_by_status(self, table: str) -> dict[str, int]:
        if table not in {"uploads", "downloads"}:
            raise ValueError("table must be uploads or downloads")
        with self._connect() as conn:
            rows = conn.execute(f"SELECT status, COUNT(*) AS count FROM {table} GROUP BY status").fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    def list_by_status(self, table: str, status: str, limit: int = 20) -> list[UploadRecord] | list[DownloadRecord]:
        if table not in {"uploads", "downloads"}:
            raise ValueError("table must be uploads or downloads")
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {table}
                WHERE status = ?
                ORDER BY last_attempt_at DESC, id DESC
                LIMIT ?
                """,
                (status, limit),
            ).fetchall()
        if table == "uploads":
            return [self._upload_from_row(row) for row in rows]
        return [self._download_from_row(row) for row in rows]

    def upsert_action_result(self, record: ActionResult) -> None:
        payload_json = json.dumps(record.payload, ensure_ascii=False, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO action_results (
                  action, status, tone, message, payload_json, started_at, ended_at, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(action) DO UPDATE SET
                  status=excluded.status,
                  tone=excluded.tone,
                  message=excluded.message,
                  payload_json=excluded.payload_json,
                  started_at=excluded.started_at,
                  ended_at=excluded.ended_at,
                  error=excluded.error
                """,
                (
                    record.action,
                    record.status,
                    record.tone,
                    record.message,
                    payload_json,
                    record.started_at,
                    record.ended_at,
                    record.error,
                ),
            )

    def get_action_result(self, action: str) -> ActionResult | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM action_results WHERE action = ?", (action,)).fetchone()
        return self._action_result_from_row(row) if row else None

    def list_action_results(self) -> list[ActionResult]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM action_results ORDER BY ended_at DESC, action ASC").fetchall()
        return [self._action_result_from_row(row) for row in rows]

    def sync_excel_notices(self, notices: list[ExcelNotice]) -> None:
        """이번 검사에서 찾은 엑셀 흔적 파일로 목록을 맞춘다. 없어진(고쳐지거나 지워진) 파일은 목록에서 뺀다."""
        with self._connect() as conn:
            current = {notice.source_path for notice in notices}
            for row in conn.execute("SELECT source_path FROM excel_notices").fetchall():
                if row["source_path"] not in current:
                    conn.execute("DELETE FROM excel_notices WHERE source_path = ?", (row["source_path"],))
            for notice in notices:
                conn.execute(
                    """
                    INSERT INTO excel_notices (
                      source_path, drive_path, log_type, machine_id, target_date_yymmdd, excel_rows, detected_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_path) DO UPDATE SET
                      drive_path=excluded.drive_path,
                      log_type=excluded.log_type,
                      machine_id=excluded.machine_id,
                      target_date_yymmdd=excluded.target_date_yymmdd,
                      detected_at=CASE WHEN excel_notices.excel_rows = excluded.excel_rows
                        THEN excel_notices.detected_at ELSE excluded.detected_at END,
                      excel_rows=excluded.excel_rows
                    """,
                    (
                        notice.source_path,
                        notice.drive_path,
                        notice.log_type,
                        notice.machine_id,
                        notice.target_date_yymmdd,
                        notice.excel_rows,
                        notice.detected_at,
                    ),
                )

    def list_excel_notices(self, include_acked: bool = False) -> list[ExcelNotice]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM excel_notices ORDER BY detected_at DESC, source_path ASC").fetchall()
        notices = [
            ExcelNotice(
                source_path=row["source_path"],
                drive_path=row["drive_path"],
                log_type=row["log_type"],
                machine_id=row["machine_id"],
                target_date_yymmdd=row["target_date_yymmdd"],
                excel_rows=row["excel_rows"],
                detected_at=row["detected_at"],
                acked_excel_rows=row["acked_excel_rows"],
            )
            for row in rows
        ]
        if include_acked:
            return notices
        return [notice for notice in notices if notice.acked_excel_rows != notice.excel_rows]

    def ack_excel_notice(self, source_path: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE excel_notices SET acked_excel_rows = excel_rows WHERE source_path = ?",
                (source_path,),
            )
        return cursor.rowcount > 0

    def retire_legacy_conflicts(self) -> int:
        """예전 하루 1파일 이름(<yymmdd>_<type>.csv)으로 남은 업로드 보류 기록을 지운다.

        조각 파일 방식에서는 이 이름을 다시 보지 않으므로, 남겨 두면 확인할 수 없는 알림만 계속 뜬다.
        """
        with self._connect() as conn:
            rows = conn.execute("SELECT id, drive_path FROM uploads WHERE status = 'conflict'").fetchall()
            stale = [row["id"] for row in rows if not CHUNK_DRIVE_NAME_RE.search(row["drive_path"])]
            for row_id in stale:
                conn.execute("DELETE FROM uploads WHERE id = ?", (row_id,))
        return len(stale)

    def clear(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM excel_notices")
            conn.execute("DELETE FROM uploads")
            conn.execute("DELETE FROM downloads")
            conn.execute("DELETE FROM action_results")
            conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('uploads', 'downloads')")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS uploads (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  source_path TEXT NOT NULL,
                  drive_file_id TEXT,
                  drive_path TEXT NOT NULL UNIQUE,
                  group_name TEXT NOT NULL,
                  log_type TEXT NOT NULL,
                  machine_id TEXT NOT NULL,
                  source_date_yyyymmdd TEXT NOT NULL,
                  target_date_yymmdd TEXT NOT NULL,
                  source_size INTEGER NOT NULL,
                  source_mtime REAL NOT NULL,
                  content_hash TEXT NOT NULL,
                  status TEXT NOT NULL,
                  attempt_count INTEGER NOT NULL DEFAULT 1,
                  uploaded_at TEXT,
                  last_attempt_at TEXT,
                  last_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS downloads (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  drive_file_id TEXT NOT NULL UNIQUE,
                  drive_path TEXT NOT NULL,
                  local_path TEXT NOT NULL,
                  group_name TEXT NOT NULL,
                  log_type TEXT NOT NULL,
                  machine_id TEXT NOT NULL,
                  target_date_yymmdd TEXT NOT NULL,
                  drive_size INTEGER NOT NULL,
                  drive_mtime TEXT NOT NULL,
                  content_hash TEXT NOT NULL,
                  status TEXT NOT NULL,
                  attempt_count INTEGER NOT NULL DEFAULT 1,
                  downloaded_at TEXT,
                  last_attempt_at TEXT,
                  last_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS excel_notices (
                  source_path TEXT PRIMARY KEY,
                  drive_path TEXT NOT NULL,
                  log_type TEXT NOT NULL,
                  machine_id TEXT NOT NULL,
                  target_date_yymmdd TEXT NOT NULL,
                  excel_rows INTEGER NOT NULL,
                  detected_at TEXT NOT NULL,
                  acked_excel_rows INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_results (
                  action TEXT PRIMARY KEY,
                  status TEXT NOT NULL,
                  tone TEXT NOT NULL,
                  message TEXT NOT NULL,
                  payload_json TEXT NOT NULL,
                  started_at TEXT,
                  ended_at TEXT,
                  error TEXT
                )
                """
            )

    @staticmethod
    def _upload_from_row(row: sqlite3.Row) -> UploadRecord:
        return UploadRecord(
            source_path=row["source_path"],
            drive_file_id=row["drive_file_id"],
            drive_path=row["drive_path"],
            group_name=row["group_name"],
            log_type=row["log_type"],
            machine_id=row["machine_id"],
            source_date_yyyymmdd=row["source_date_yyyymmdd"],
            target_date_yymmdd=row["target_date_yymmdd"],
            source_size=row["source_size"],
            source_mtime=row["source_mtime"],
            content_hash=row["content_hash"],
            status=row["status"],
            attempt_count=row["attempt_count"],
            uploaded_at=row["uploaded_at"],
            last_attempt_at=row["last_attempt_at"],
            last_error=row["last_error"],
        )

    @staticmethod
    def _download_from_row(row: sqlite3.Row) -> DownloadRecord:
        return DownloadRecord(
            drive_file_id=row["drive_file_id"],
            drive_path=row["drive_path"],
            local_path=row["local_path"],
            group_name=row["group_name"],
            log_type=row["log_type"],
            machine_id=row["machine_id"],
            target_date_yymmdd=row["target_date_yymmdd"],
            drive_size=row["drive_size"],
            drive_mtime=row["drive_mtime"],
            content_hash=row["content_hash"],
            status=row["status"],
            attempt_count=row["attempt_count"],
            downloaded_at=row["downloaded_at"],
            last_attempt_at=row["last_attempt_at"],
            last_error=row["last_error"],
        )

    @staticmethod
    def _action_result_from_row(row: sqlite3.Row) -> ActionResult:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        return ActionResult(
            action=row["action"],
            status=row["status"],
            tone=row["tone"],
            message=row["message"],
            payload=payload if isinstance(payload, dict) else {},
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            error=row["error"],
        )


def reset_state_database(db_path: Path) -> dict[str, object]:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    existed = path.exists()
    if existed:
        backup_path = _next_backup_path(path)
        _backup_sqlite_database(path, backup_path)
    repo = StateRepository(path)
    repo.clear()
    return {
        "reset": True,
        "state_db": str(path),
        "backup_path": str(backup_path) if backup_path else None,
        "had_existing_db": existed,
    }


def _backup_sqlite_database(source_path: Path, backup_path: Path) -> None:
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _next_backup_path(path: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{timestamp}")
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{timestamp}-{index}")
        index += 1
    return candidate
