from __future__ import annotations

import codecs
import csv
import os
import re
from dataclasses import dataclass
from typing import NamedTuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

from log_csv_gather.config import AppConfig
from log_csv_gather.log_rows import ROW_TIME_RE, excel_row_time

DATE_RE = re.compile(r"^\d{8}$")
# 작업자가 로그가 커진 날짜 폴더를 "20261201 1", "20261202-1"처럼 이름 바꿔 나누므로, 앞 8자리가 날짜인 폴더를 모두 받는다.
SPLIT_DATE_DIR_RE = re.compile(r"^(\d{8})(?!\d)")
LEGACY_HEADER_PREFIX = b"Time,"
FIRST_ROW_SCAN_BYTES = 256 * 1024
FIRST_ROW_READ_STEP = 8 * 1024
SHORT_DATE_RE = re.compile(r"^\d{6}$")
SUMMARY_MARKER = "总数据"
DAILY_SOURCE_UTC_OFFSET = timedelta(hours=7)
DAILY_SOURCE_TIMEZONE = timezone(DAILY_SOURCE_UTC_OFFSET, name="ICT")
CURRENT_MES_LOG_TYPES = ("Digital", "Analog", "ANCRMIC", "ANCRSensor")
RANC_LOG_TYPES = ("X", "Y", "Z", "XYZ")
# 로그 종류와 원본 폴더 이름이 다른 경우. RANC 검사기는 X/Y/Z를 SN 기준으로 묶은 파일을 merged 폴더에 쓴다.
RANC_SOURCE_FOLDERS = {"XYZ": "merged"}
# 원본 프로그램이 통째로 다시 쓰는 파생 파일. 덧붙기 규칙 대신, 내용이 바뀌면 Drive와 관리 PC 사본을 덮어쓴다.
# (원본인 X/Y/Z는 계속 덧붙기 규칙으로 보호되므로, 이 파일은 언제든 다시 만들어질 수 있다.)
REPLACEABLE_LOG_TYPES = frozenset({"XYZ"})
PROFILE_LEGACY_FILENAMES = {
    "current_mes_daily": ("barcode_control_test.csv",),
    "ranc_daily": ("inspection_results.csv",),
}
PROFILE_CSV_HEADERS = {
    "current_mes_daily": (
        "datetime",
        "SN",
        "result",
        "raw_current",
        "current_mA",
        "type",
        "spec",
        "Vop",
    ),
    "ranc_daily": (
        "Timestamp",
        "Input_Filename",
        "dBFS",
        "Vrms",
        "LSB",
        "SENS",
        "g",
        "Judgement",
        "Noise_Level",
    ),
}
PROFILE_CSV_ENCODINGS = {
    "current_mes_daily": "utf-8-sig",
    "ranc_daily": "utf-8",
}


@dataclass(frozen=True)
class UploadCandidate:
    source_path: Path
    drive_path: str
    group_name: str
    log_type: str
    machine_id: str
    source_date_yyyymmdd: str
    target_date_yymmdd: str
    source_size: int
    source_mtime: float
    chunk_start: str | None = None
    # 엑셀로 저장된 흔적: 첫 원래 형식 행 앞(없으면 파일 전체)에 있는 엑셀 형식 행 수. 0이면 깨끗한 파일.
    excel_rows: int = 0


class FirstRowInfo(NamedTuple):
    chunk_start: str | None
    looks_like_inspector_log: bool
    excel_rows: int = 0


@dataclass(frozen=True)
class UploadScanReport:
    candidates: list[UploadCandidate]
    current_day: int = 0
    unstable: int = 0
    invalid_name: int = 0
    invalid_content: int = 0
    legacy_ignored: int = 0
    duplicate_chunks: int = 0


def chunk_drive_filename(target_date_yymmdd: str, log_type: str, chunk_start: str | None) -> str:
    """Drive 파일 이름. chunk_start(첫 행 시각 HHMMSS)가 있으면 조각 파일, 없으면 예전 하루 1파일 이름."""
    if chunk_start:
        return f"{target_date_yymmdd}_{log_type}_{chunk_start}.csv"
    return f"{target_date_yymmdd}_{log_type}.csv"


def read_first_row_time(csv_file: Path) -> FirstRowInfo:
    """첫 원래 형식 행의 시각(HHMMSS)과 검사기 로그 형식 여부, 엑셀 흔적을 돌려준다.

    폴더 이름이 바뀌어도 첫 행 시각은 그대로이므로, 이 값을 조각 파일의 식별자로 쓴다.
    평소에는 앞부분(FIRST_ROW_SCAN_BYTES)만 읽는다. 엑셀로 저장된 파일은 앞쪽 행이 모두 엑셀 형식으로 바뀌고
    저장 뒤에 검사기가 이어 쓴 행만 원래 형식이라, 엑셀 행이 보이면 원래 형식 행이 나올 때까지 끝까지 읽는다.
    원래 형식 행이 하나도 없으면 첫 엑셀 행 시각(초가 없으면 00)을 쓴다.
    """
    first_line: bytes | None = None
    excel_rows = 0
    excel_start: str | None = None
    consumed = 0
    pending = b""
    with csv_file.open("rb") as file:
        while True:
            block = file.read(FIRST_ROW_READ_STEP)
            consumed += len(block)
            pending += block
            lines = pending.split(b"\n")
            # 마지막 줄은 블록 경계에서 잘렸을 수 있으므로, 파일 끝이 아니면 다음 블록과 이어 본다.
            pending = lines.pop() if block else b""
            for raw in lines:
                line = raw.rstrip(b"\r")
                if first_line is None:
                    first_line = line
                match = ROW_TIME_RE.match(line)
                if match:
                    return FirstRowInfo(
                        b"".join(match.groups()[3:]).decode("ascii"), _looks_like_inspector(first_line), excel_rows
                    )
                when = excel_row_time(line)
                if when is not None:
                    excel_rows += 1
                    if excel_start is None:
                        excel_start = when.strftime("%H%M%S")
            if not block or (consumed >= FIRST_ROW_SCAN_BYTES and excel_rows == 0):
                break
    if first_line is None:
        first_line = pending
    return FirstRowInfo(excel_start, _looks_like_inspector(first_line), excel_rows)


def _looks_like_inspector(first_line: bytes) -> bool:
    return first_line.lstrip(codecs.BOM_UTF8).startswith(LEGACY_HEADER_PREFIX)


def yyyymmdd_to_yymmdd(value: str) -> str:
    if not DATE_RE.match(value):
        raise ValueError(f"expected YYYYMMDD date folder, got {value!r}")
    return value[2:]


def expected_source_folders(config: AppConfig) -> list[str]:
    if config.source_profile == "current_mes_daily":
        return list(CURRENT_MES_LOG_TYPES)
    if config.source_profile == "ranc_daily":
        return [RANC_SOURCE_FOLDERS.get(log_type, log_type) for log_type in RANC_LOG_TYPES]
    return sorted(
        source_folder
        for source_folder in config.log_type_mappings
        if source_folder not in set(config.ignore_dirs)
    )


def scan_upload_candidates(config: AppConfig, now: datetime | None = None) -> list[UploadCandidate]:
    return scan_upload_report(config, now=now).candidates


def scan_upload_report(config: AppConfig, now: datetime | None = None) -> UploadScanReport:
    config.validate()
    if config.role != "uploader":
        raise ValueError("scan_upload_report requires uploader config")
    if config.source_root is None or config.group_name is None or config.machine_id is None:
        raise ValueError("uploader config is incomplete")
    if not config.source_root.is_dir():
        raise ValueError(f"source_root does not exist or is not a directory: {config.source_root}")

    now = now or datetime.now(timezone.utc)
    stable_before = now.timestamp() - (config.file_stable_minutes * 60)
    if config.source_profile == "current_mes_daily":
        return _scan_daily_profile(
            config,
            now=now,
            stable_before=stable_before,
            log_types=CURRENT_MES_LOG_TYPES,
            filename_marker="Current",
        )
    if config.source_profile == "ranc_daily":
        return _scan_daily_profile(
            config,
            now=now,
            stable_before=stable_before,
            log_types=RANC_LOG_TYPES,
            filename_marker="RANC",
        )
    return _scan_legacy_summary(config, stable_before=stable_before)


def _scan_legacy_summary(config: AppConfig, *, stable_before: float) -> UploadScanReport:
    assert config.source_root is not None
    assert config.group_name is not None
    assert config.machine_id is not None
    ignored = set(config.ignore_dirs)
    candidates: list[UploadCandidate] = []
    unstable = 0
    invalid_name = 0
    legacy_ignored = 0

    for source_folder, log_type in sorted(config.log_type_mappings.items()):
        if source_folder in ignored:
            ignored_root = config.source_root / source_folder
            if ignored_root.is_dir():
                legacy_ignored += sum(1 for path in ignored_root.rglob("*.csv") if path.is_file())
            continue
        root = config.source_root / source_folder
        if not root.is_dir():
            continue
        for date_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            date_match = SPLIT_DATE_DIR_RE.match(date_dir.name)
            source_date = date_match.group(1) if date_match else None
            if source_date is not None:
                try:
                    datetime.strptime(source_date, "%Y%m%d")
                except ValueError:
                    source_date = None
            if source_date is None:
                invalid_name += sum(1 for path in date_dir.glob("*.csv") if path.is_file())
                continue
            target_date = yyyymmdd_to_yymmdd(source_date)
            for csv_file in sorted(date_dir.glob("*.csv")):
                if SUMMARY_MARKER not in csv_file.name:
                    continue
                stat = csv_file.stat()
                if stat.st_mtime > stable_before:
                    unstable += 1
                    continue
                try:
                    chunk_start, looks_like_inspector_log, excel_rows = read_first_row_time(csv_file)
                except OSError:
                    unstable += 1
                    continue
                if chunk_start is None and looks_like_inspector_log:
                    # 헤더만 있고 아직 검사 행이 없는 파일: 첫 행이 생길 때까지 기다린다.
                    unstable += 1
                    continue
                if chunk_start is None and date_dir.name != source_date:
                    # 형식을 알 수 없는 파일은 예전처럼 원래 날짜 폴더 것만 올린다.
                    invalid_name += 1
                    continue
                drive_path = "/".join(
                    [
                        "logs",
                        config.group_name,
                        log_type,
                        config.machine_id,
                        target_date,
                        chunk_drive_filename(target_date, log_type, chunk_start),
                    ]
                )
                candidates.append(
                    UploadCandidate(
                        source_path=csv_file,
                        drive_path=drive_path,
                        group_name=config.group_name,
                        log_type=log_type,
                        machine_id=config.machine_id,
                        source_date_yyyymmdd=source_date,
                        target_date_yymmdd=target_date,
                        source_size=stat.st_size,
                        source_mtime=stat.st_mtime,
                        chunk_start=chunk_start,
                        excel_rows=excel_rows,
                    )
                )
    # 폴더를 이름만 바꾸지 않고 복사해 둔 경우, 같은 첫 행 시각의 파일이 여러 개 생긴다. 가장 큰(최신) 것만 올린다.
    largest: dict[str, UploadCandidate] = {}
    for candidate in candidates:
        current = largest.get(candidate.drive_path)
        if current is None or candidate.source_size > current.source_size:
            largest[candidate.drive_path] = candidate
    duplicate_chunks = len(candidates) - len(largest)
    candidates = [candidate for candidate in candidates if largest[candidate.drive_path] is candidate]
    return UploadScanReport(
        candidates=candidates,
        unstable=unstable,
        invalid_name=invalid_name,
        legacy_ignored=legacy_ignored,
        duplicate_chunks=duplicate_chunks,
    )


def _scan_daily_profile(
    config: AppConfig,
    *,
    now: datetime,
    stable_before: float,
    log_types: tuple[str, ...],
    filename_marker: str,
) -> UploadScanReport:
    assert config.source_root is not None
    assert config.group_name is not None
    assert config.machine_id is not None
    today_source_timezone = now.astimezone(DAILY_SOURCE_TIMEZONE).date()
    candidates: list[UploadCandidate] = []
    current_day = 0
    unstable = 0
    invalid_name = 0
    invalid_content = 0
    legacy_ignored = sum(
        1
        for filename in PROFILE_LEGACY_FILENAMES.get(config.source_profile, ())
        if (config.source_root / filename).is_file()
    )

    for log_type in log_types:
        source_folder = RANC_SOURCE_FOLDERS.get(log_type, log_type) if config.source_profile == "ranc_daily" else log_type
        root = config.source_root / source_folder
        if not root.is_dir():
            continue
        # 날짜별 원본 파일. 예전 구조는 <종류>/<YYMMDD>/<YYMMDD>_<표시>_<종류>.csv,
        # RANC 검사기 2026-12-19 버전부터 X/Y/Z는 날짜 폴더 없이 <종류>/<YYMMDD>_<표시>_<종류>.csv 이다.
        # 검사기를 바꾼 날에는 같은 날짜 파일이 두 곳에 나뉘어 있을 수 있다.
        sources_by_date: dict[str, list[Path]] = {}
        for date_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            target_date = date_dir.name
            if not SHORT_DATE_RE.fullmatch(target_date):
                invalid_name += sum(1 for path in date_dir.glob("*.csv") if path.is_file())
                continue
            expected_filename = f"{target_date}_{filename_marker}_{log_type}.csv"
            csv_files = sorted(path for path in date_dir.iterdir() if path.is_file() and path.suffix == ".csv")
            invalid_name += sum(1 for path in csv_files if path.name != expected_filename)
            csv_file = next((path for path in csv_files if path.name == expected_filename), None)
            if csv_file is not None:
                sources_by_date.setdefault(target_date, []).append(csv_file)
        flat_name = re.compile(rf"^(\d{{6}})_{re.escape(filename_marker)}_{re.escape(log_type)}\.csv$")
        for csv_file in sorted(path for path in root.iterdir() if path.is_file() and path.suffix == ".csv"):
            match = flat_name.match(csv_file.name)
            if match is None:
                if config.source_profile == "ranc_daily":
                    invalid_name += 1
                continue
            sources_by_date.setdefault(match.group(1), []).append(csv_file)

        for target_date, source_files in sorted(sources_by_date.items()):
            source_date = f"20{target_date}"
            try:
                embedded_date = datetime.strptime(source_date, "%Y%m%d").date()
            except ValueError:
                invalid_name += len(source_files)
                continue
            if embedded_date == today_source_timezone:
                current_day += 1
                continue
            if embedded_date > today_source_timezone:
                invalid_name += 1
                continue
            if any(path.stat().st_mtime > stable_before for path in source_files):
                unstable += 1
                continue
            if not all(_daily_csv_header_is_valid(path, config.source_profile, log_type) for path in source_files):
                invalid_content += 1
                continue
            csv_file = source_files[0]
            if len(source_files) > 1:
                assert config.state_dir is not None
                csv_file = _combine_daily_sources(
                    source_files, config.state_dir / "combined_daily" / log_type / f"{target_date}_{log_type}.csv"
                )
            stat = csv_file.stat()

            drive_path = "/".join(
                [
                    "logs",
                    config.group_name,
                    log_type,
                    config.machine_id,
                    target_date,
                    f"{target_date}_{log_type}.csv",
                ]
            )
            candidates.append(
                UploadCandidate(
                    source_path=csv_file,
                    drive_path=drive_path,
                    group_name=config.group_name,
                    log_type=log_type,
                    machine_id=config.machine_id,
                    source_date_yyyymmdd=source_date,
                    target_date_yymmdd=target_date,
                    source_size=stat.st_size,
                    source_mtime=stat.st_mtime,
                )
            )
    return UploadScanReport(
        candidates=sorted(candidates, key=lambda candidate: str(candidate.source_path)),
        current_day=current_day,
        unstable=unstable,
        invalid_name=invalid_name,
        invalid_content=invalid_content,
        legacy_ignored=legacy_ignored,
    )


def ranc_merged_header() -> tuple[str, ...]:
    """RANC 검사기의 merged/<날짜>/<날짜>_RANC_XYZ.csv 헤더: SN, X_Timestamp, X_dBFS, …, Z_Noise_Level."""
    fields = [field for field in PROFILE_CSV_HEADERS["ranc_daily"] if field != "Input_Filename"]
    return ("SN",) + tuple(f"{group}_{field}" for group in ("X", "Y", "Z") for field in fields)


def _combine_daily_sources(source_files: list[Path], output_path: Path) -> Path:
    """같은 날짜 원본이 날짜 폴더와 종류 폴더 바로 아래로 나뉜 경우, 한 파일로 이어 붙여 올린다.

    예전 위치(날짜 폴더) 파일을 먼저, 새 위치 파일을 뒤에 둔다. 헤더는 한 번만, 같은 행은 한 번만 넣는다.
    내용이 같으면 파일을 다시 쓰지 않아 수정 시각이 유지된다(매 실행 다시 올리지 않게).
    """
    lines: list[bytes] = []
    seen: set[bytes] = set()
    newline = b"\r\n"
    # source_files는 날짜 폴더 파일이 먼저 오도록 모아 둔 순서 그대로 쓴다.
    for index, path in enumerate(source_files):
        data = path.read_bytes()
        if index == 0 and b"\r\n" not in data[:4096] and b"\n" in data[:4096]:
            newline = b"\n"
        file_lines = data.splitlines()
        if not file_lines:
            continue
        header, rows = file_lines[0], file_lines[1:]
        if not lines:
            lines.append(header)
        for row in rows:
            if row.strip() and row not in seen:
                seen.add(row)
                lines.append(row)
    content = newline.join(lines) + newline
    if not output_path.exists() or output_path.read_bytes() != content:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_name(output_path.name + ".part")
        temp_path.write_bytes(content)
        os.replace(temp_path, output_path)
    return output_path


def _daily_csv_header_is_valid(csv_file: Path, source_profile: str, log_type: str | None = None) -> bool:
    expected_header = PROFILE_CSV_HEADERS[source_profile]
    encoding = PROFILE_CSV_ENCODINGS[source_profile]
    is_merged = source_profile == "ranc_daily" and log_type == "XYZ"
    if is_merged:
        # 검사기가 utf-8-sig(BOM 포함)로 쓴다.
        expected_header = ranc_merged_header()
        encoding = "utf-8-sig"
    try:
        with csv_file.open("rb") as raw_file:
            has_utf8_bom = raw_file.read(len(codecs.BOM_UTF8)) == codecs.BOM_UTF8
        if (source_profile == "current_mes_daily" or is_merged) != has_utf8_bom:
            return False
        with csv_file.open("r", encoding=encoding, newline="") as text_file:
            header = next(csv.reader(text_file), None)
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    actual_header = tuple(header or ())
    if source_profile == "ranc_daily" and not is_merged:
        # 검사기 2026-09 이후 버전은 Input_Filename 컬럼을 SN으로 바꿔 쓴다. 두 형식 모두 받는다.
        sn_header = tuple("SN" if field == "Input_Filename" else field for field in expected_header)
        return actual_header in (expected_header, sn_header)
    return actual_header == expected_header
