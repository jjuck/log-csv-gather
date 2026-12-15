"""날짜별 수집 현황: 하루치 로그의 검사 수, 시각 범위, 데이터가 있는 시간대, 긴 공백.

대시보드에서 "오늘 로그가 다 들어왔나"를 한눈에 보기 위한 요약이다.
- 다운로드 PC: download_root의 하루치(합본) 파일을 읽는다.
- 업로드 PC: source_root의 날짜 폴더(이름 바꿔 나눈 폴더 포함)를 읽고, 업로드 기록과 맞춰 본다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from log_csv_gather.config import AppConfig
from log_csv_gather.merge import PARTS_DIR_NAME
from log_csv_gather.scanner import ROW_TIME_RE, SPLIT_DATE_DIR_RE, SUMMARY_MARKER
from log_csv_gather.state import StateRepository

# 이 시간보다 긴 행 간격은 화면에서 "공백"으로 강조한다. 점심·교대 같은 짧은 정지는 넘기도록 넉넉히 잡는다.
DEFAULT_GAP_MINUTES = 120
# 데이터가 있는 시간대(세그먼트)를 나누는 간격. 이보다 짧은 정지는 한 덩어리로 그린다.
SEGMENT_BREAK_MINUTES = 20
MAX_DAYS = 60
# 날짜·검사기별 요약 결과 캐시(같은 프로세스 안에서만). 60일 × 검사기 수십 대를 넉넉히 담는다.
SUMMARY_CACHE_LIMIT = 4096
_SUMMARY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


@dataclass
class _DayStats:
    rows: int = 0
    minutes: list[int] = field(default_factory=list)


def collection_overview(config: AppConfig, days: int = 14, gap_minutes: int = DEFAULT_GAP_MINUTES) -> dict[str, Any]:
    days = max(1, min(days, MAX_DAYS))
    if config.role == "downloader":
        entries = _downloader_entries(config, days, gap_minutes)
    else:
        entries = _uploader_entries(config, days, gap_minutes)
    return {
        "role": config.role,
        "days": days,
        "gap_minutes": gap_minutes,
        "entries": entries,
        "dates": sorted({entry["date"] for entry in entries}, reverse=True),
    }


def summarize_rows(paths: list[Path], gap_minutes: int = DEFAULT_GAP_MINUTES) -> dict[str, Any]:
    """여러 파일의 검사 행을 합쳐(같은 행은 하나로) 요약한다.

    화면이 1분마다 다시 묻기 때문에, 파일 크기·수정 시각이 그대로면 앞서 계산한 결과를 쓴다.
    """
    key = (gap_minutes, tuple((str(path), *_signature(path)) for path in paths))
    cached = _SUMMARY_CACHE.get(key)
    if cached is not None:
        return cached
    result = _summarize_rows_uncached(paths, gap_minutes)
    if len(_SUMMARY_CACHE) >= SUMMARY_CACHE_LIMIT:
        _SUMMARY_CACHE.pop(next(iter(_SUMMARY_CACHE)))
    _SUMMARY_CACHE[key] = result
    return result


def _signature(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (-1, -1)
    return (stat.st_size, stat.st_mtime_ns)


def _summarize_rows_uncached(paths: list[Path], gap_minutes: int) -> dict[str, Any]:
    rows: set[bytes] = set()
    for path in paths:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        rows.update(line for line in data.splitlines() if ROW_TIME_RE.match(line))
    minutes = sorted(_minute_of_day(line) for line in rows)
    segments: list[list[int]] = []
    gaps: list[list[int]] = []
    for minute in minutes:
        if segments and minute - segments[-1][1] <= SEGMENT_BREAK_MINUTES:
            segments[-1][1] = minute
            continue
        if segments and minute - segments[-1][1] >= gap_minutes:
            gaps.append([segments[-1][1], minute])
        segments.append([minute, minute])
    ordered = sorted(rows)
    return {
        "rows": len(rows),
        "first_time": _hhmm(ordered[0]) if ordered else None,
        "last_time": _hhmm(ordered[-1]) if ordered else None,
        "segments": segments,
        "gaps": gaps,
    }


def _downloader_entries(config: AppConfig, days: int, gap_minutes: int) -> list[dict[str, Any]]:
    root = config.download_root
    if root is None or not root.is_dir():
        return []
    # 구조: <root>/<group>/<log_type>/<machine>/<yymmdd>/<yymmdd>_<log_type>.csv
    by_date: dict[str, list[tuple[str, str, str, Path]]] = {}
    for group_dir in _subdirs(root):
        for type_dir in _subdirs(group_dir):
            for machine_dir in _subdirs(type_dir):
                for date_dir in _subdirs(machine_dir):
                    if len(date_dir.name) != 6 or not date_dir.name.isdigit():
                        continue
                    by_date.setdefault(date_dir.name, []).append(
                        (group_dir.name, type_dir.name, machine_dir.name, date_dir)
                    )
    entries: list[dict[str, Any]] = []
    for date in sorted(by_date, reverse=True)[:days]:
        for group, log_type, machine, date_dir in sorted(by_date[date]):
            daily = date_dir / f"{date}_{log_type}.csv"
            parts_dir = date_dir / PARTS_DIR_NAME
            part_count = len(list(parts_dir.glob("*.csv"))) if parts_dir.is_dir() else 0
            paths = [daily] if daily.exists() else sorted(parts_dir.glob("*.csv")) if part_count else []
            summary = summarize_rows(paths, gap_minutes)
            entries.append(
                {
                    "date": date,
                    "group": group,
                    "log_type": log_type,
                    "machine": machine,
                    "parts": max(part_count, 1 if daily.exists() else 0),
                    "pending_parts": 0,
                    **summary,
                }
            )
    return entries


def _uploader_entries(config: AppConfig, days: int, gap_minutes: int) -> list[dict[str, Any]]:
    root = config.source_root
    if root is None or not root.is_dir() or config.source_profile != "legacy_summary":
        return []
    uploaded_sources = _uploaded_source_sizes(config)
    by_key: dict[tuple[str, str], list[Path]] = {}
    for source_folder, log_type in sorted(config.log_type_mappings.items()):
        if source_folder in set(config.ignore_dirs):
            continue
        folder = root / source_folder
        for date_dir in _subdirs(folder):
            match = SPLIT_DATE_DIR_RE.match(date_dir.name)
            if not match:
                continue
            date = match.group(1)[2:]
            files = [path for path in date_dir.glob("*.csv") if SUMMARY_MARKER in path.name and path.is_file()]
            by_key.setdefault((date, log_type), []).extend(files)
    dates = sorted({date for date, _ in by_key}, reverse=True)[:days]
    entries: list[dict[str, Any]] = []
    for date in dates:
        for (entry_date, log_type), files in sorted(by_key.items()):
            if entry_date != date:
                continue
            pending = sum(1 for path in files if uploaded_sources.get(str(path)) != _size(path))
            entries.append(
                {
                    "date": date,
                    "group": config.group_name or "-",
                    "log_type": log_type,
                    "machine": config.machine_id or "-",
                    "parts": len(files),
                    "pending_parts": pending,
                    **summarize_rows(sorted(files), gap_minutes),
                }
            )
    return entries


def _uploaded_source_sizes(config: AppConfig) -> dict[str, int]:
    repo = StateRepository(config.state_dir / "state.sqlite")
    sizes: dict[str, int] = {}
    for record in repo.list_by_status("uploads", "uploaded", limit=100000):
        sizes[record.source_path] = record.source_size
    return sizes


def _subdirs(path: Path) -> list[Path]:
    try:
        return sorted(child for child in path.iterdir() if child.is_dir() and not child.name.startswith("_"))
    except OSError:
        return []


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _minute_of_day(line: bytes) -> int:
    match = ROW_TIME_RE.match(line)
    assert match is not None
    return int(match.group(4)) * 60 + int(match.group(5))


def _hhmm(line: bytes) -> str:
    match = ROW_TIME_RE.match(line)
    assert match is not None
    return f"{match.group(4).decode()}:{match.group(5).decode()}"


def format_date_label(yymmdd: str) -> str:
    try:
        return datetime.strptime(yymmdd, "%y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return yymmdd
