from __future__ import annotations

import codecs
import csv
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from log_csv_gather.config import AppConfig

DATE_RE = re.compile(r"^\d{8}$")
SHORT_DATE_RE = re.compile(r"^\d{6}$")
SUMMARY_MARKER = "总数据"
DAILY_SOURCE_UTC_OFFSET = timedelta(hours=7)
DAILY_SOURCE_TIMEZONE = timezone(DAILY_SOURCE_UTC_OFFSET, name="ICT")
CURRENT_MES_LOG_TYPES = ("Digital", "Analog", "ANCRMIC", "ANCRSensor")
RANC_LOG_TYPES = ("X", "Y", "Z")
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


@dataclass(frozen=True)
class UploadScanReport:
    candidates: list[UploadCandidate]
    current_day: int = 0
    unstable: int = 0
    invalid_name: int = 0
    invalid_content: int = 0
    legacy_ignored: int = 0


def yyyymmdd_to_yymmdd(value: str) -> str:
    if not DATE_RE.match(value):
        raise ValueError(f"expected YYYYMMDD date folder, got {value!r}")
    return value[2:]


def expected_source_folders(config: AppConfig) -> list[str]:
    if config.source_profile == "current_mes_daily":
        return list(CURRENT_MES_LOG_TYPES)
    if config.source_profile == "ranc_daily":
        return list(RANC_LOG_TYPES)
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
            if not DATE_RE.match(date_dir.name):
                invalid_name += sum(1 for path in date_dir.glob("*.csv") if path.is_file())
                continue
            target_date = yyyymmdd_to_yymmdd(date_dir.name)
            for csv_file in sorted(date_dir.glob("*.csv")):
                if SUMMARY_MARKER not in csv_file.name:
                    continue
                stat = csv_file.stat()
                if stat.st_mtime > stable_before:
                    unstable += 1
                    continue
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
                        source_date_yyyymmdd=date_dir.name,
                        target_date_yymmdd=target_date,
                        source_size=stat.st_size,
                        source_mtime=stat.st_mtime,
                    )
                )
    return UploadScanReport(
        candidates=candidates,
        unstable=unstable,
        invalid_name=invalid_name,
        legacy_ignored=legacy_ignored,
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
        root = config.source_root / log_type
        if not root.is_dir():
            continue
        for date_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            target_date = date_dir.name
            if not SHORT_DATE_RE.fullmatch(target_date):
                invalid_name += sum(1 for path in date_dir.glob("*.csv") if path.is_file())
                continue
            source_date = f"20{target_date}"
            try:
                embedded_date = datetime.strptime(source_date, "%Y%m%d").date()
            except ValueError:
                invalid_name += sum(1 for path in date_dir.glob("*.csv") if path.is_file())
                continue

            expected_filename = f"{target_date}_{filename_marker}_{log_type}.csv"
            csv_files = sorted(path for path in date_dir.iterdir() if path.is_file() and path.suffix == ".csv")
            invalid_name += sum(1 for path in csv_files if path.name != expected_filename)
            csv_file = next((path for path in csv_files if path.name == expected_filename), None)
            if csv_file is None:
                continue
            if embedded_date == today_source_timezone:
                current_day += 1
                continue
            if embedded_date > today_source_timezone:
                invalid_name += 1
                continue
            stat = csv_file.stat()
            if stat.st_mtime > stable_before:
                unstable += 1
                continue
            if not _daily_csv_header_is_valid(csv_file, config.source_profile):
                invalid_content += 1
                continue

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


def _daily_csv_header_is_valid(csv_file: Path, source_profile: str) -> bool:
    expected_header = PROFILE_CSV_HEADERS[source_profile]
    encoding = PROFILE_CSV_ENCODINGS[source_profile]
    try:
        with csv_file.open("rb") as raw_file:
            has_utf8_bom = raw_file.read(len(codecs.BOM_UTF8)) == codecs.BOM_UTF8
        if (source_profile == "current_mes_daily") != has_utf8_bom:
            return False
        with csv_file.open("r", encoding=encoding, newline="") as text_file:
            header = next(csv.reader(text_file), None)
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    actual_header = tuple(header or ())
    if source_profile == "ranc_daily":
        # 검사기 2026-09 이후 버전은 Input_Filename 컬럼을 SN으로 바꿔 쓴다. 두 형식 모두 받는다.
        sn_header = tuple("SN" if field == "Input_Filename" else field for field in expected_header)
        return actual_header in (expected_header, sn_header)
    return actual_header == expected_header
