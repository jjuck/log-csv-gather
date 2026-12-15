"""현장 PC(업로더) 상태 모아 보기.

현장 PC는 실행할 때마다 Drive의 status/uploaders/<PC이름>.json에 마지막 실행 결과를 올린다.
관리 PC는 받아오기를 할 때 이 파일들을 state_dir/uploader_status.json으로 모아 두고,
화면은 이 로컬 파일만 읽는다(화면을 열 때마다 Drive에 묻지 않도록).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from log_csv_gather.drive import DriveAdapter

logger = logging.getLogger(__name__)

UPLOADER_STATUS_PREFIX = "status/uploaders/"
CACHE_FILENAME = "uploader_status.json"
DEFAULT_INTERVAL_MINUTES = 60


def sync_uploader_statuses(state_dir: Path, drive: DriveAdapter, now: datetime | None = None) -> int:
    """Drive의 현장 PC 상태 파일을 로컬로 모은다. 바뀐 파일(md5 기준)만 내려받는다. 모은 수를 돌려준다."""
    now = now or datetime.now(timezone.utc)
    cache_path = state_dir / CACHE_FILENAME
    previous = {entry.get("drive_id"): entry for entry in _read_cache(cache_path).get("uploaders", [])}
    entries: list[dict[str, Any]] = []
    temp_path = state_dir / (CACHE_FILENAME + ".download")
    for drive_file in drive.list_files(UPLOADER_STATUS_PREFIX):
        if not drive_file.name.endswith(".json"):
            continue
        old = previous.get(drive_file.id)
        if old and old.get("md5") == drive_file.md5_checksum and drive_file.md5_checksum:
            entries.append(old)
            continue
        try:
            drive.download_file(drive_file.id, temp_path)
            status = json.loads(temp_path.read_text(encoding="utf-8"))
        except Exception as exc:  # 상태 파일 하나가 깨져도 나머지는 모은다.
            logger.warning("uploader status read failed for %s: %s", drive_file.path, exc)
            if old:
                entries.append(old)
            continue
        finally:
            temp_path.unlink(missing_ok=True)
        if isinstance(status, dict):
            entries.append({"drive_id": drive_file.id, "md5": drive_file.md5_checksum, "name": drive_file.name, "status": status})
    _write_cache(cache_path, {"synced_at": now.isoformat(), "uploaders": entries})
    return len(entries)


def field_status_overview(state_dir: Path, now: datetime | None = None) -> dict[str, Any]:
    """검사기별 최신 상태 하나씩. PC 이름이 바뀌어 남은 옛 상태 파일은 같은 검사기의 최신 것에 가려진다."""
    now = now or datetime.now(timezone.utc)
    cache = _read_cache(state_dir / CACHE_FILENAME)
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in cache.get("uploaders", []):
        status = entry.get("status") or {}
        key = (
            str(status.get("group_name") or "-"),
            str(status.get("source_profile") or "-"),
            str(status.get("machine_id") or status.get("pc_id") or entry.get("name") or "-"),
        )
        if key not in latest or str(status.get("last_run_at") or "") > str(latest[key].get("last_run_at") or ""):
            latest[key] = status
    rows = [_row(status, now) for status in latest.values()]
    rows.sort(key=lambda row: ({"stopped": 0, "error": 1, "late": 2, "ok": 3}[row["state"]], row["machine_id"]))
    return {"synced_at": cache.get("synced_at"), "uploaders": rows}


def _row(status: dict[str, Any], now: datetime) -> dict[str, Any]:
    last_run = _parse_time(status.get("last_run_at"))
    age_minutes = int((now - last_run).total_seconds() // 60) if last_run else None
    interval = int(status.get("scheduler_interval_minutes") or DEFAULT_INTERVAL_MINUTES)
    failed = int(status.get("failed_count") or 0)
    conflicts = int(status.get("conflict_count") or 0)
    if age_minutes is None or age_minutes > 24 * 60:
        state = "stopped"
    elif failed or conflicts:
        state = "error"
    elif age_minutes > max(interval * 2, interval + 60):
        state = "late"
    else:
        state = "ok"
    return {
        "machine_id": str(status.get("machine_id") or status.get("pc_id") or "-"),
        "pc_id": str(status.get("pc_id") or "-"),
        "group_name": status.get("group_name"),
        "source_profile": status.get("source_profile"),
        "last_run_at": status.get("last_run_at"),
        "last_success_at": status.get("last_success_at"),
        "age_minutes": age_minutes,
        "interval_minutes": interval,
        "success_count": int(status.get("success_count") or 0),
        "failed_count": failed,
        "conflict_count": conflicts,
        "last_error": status.get("last_error"),
        "state": state,
    }


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(partial, path)
