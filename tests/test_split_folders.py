"""작업자가 로그가 커진 날짜 폴더 이름을 바꿔 나누는 경우("20261201 1", "20261202-1")의 수집·합치기."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from log_csv_gather.config import AppConfig
from log_csv_gather.merge import merge_date_dir
from log_csv_gather.scanner import SUMMARY_MARKER, scan_upload_report
from log_csv_gather.state import StateRepository
from log_csv_gather.workflows import parse_drive_log_path, run_download, run_upload

from tests.fakes import FakeDriveAdapter

SOURCE_FOLDER = "HM-3903-011 Test data"
HEADER = b"Time,Overall TestResult,Result Info:\r\n,,,,,Lower Limit,-26.8\r\n,,,,,Upper Limit,-20.8\r\n"
DRIVE_DIR = "logs/Array_MIC/3903/HY_MIC_Machine_1/261201"


def _row(time: str, serial: str) -> bytes:
    return f"2026/12/01 {time},Pass,SN,{serial}\r\n".encode("ascii")


def _write(path: Path, content: bytes, mtime: datetime) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def _summary(root: Path, folder: str, content: bytes, mtime: datetime) -> Path:
    return _write(root / SOURCE_FOLDER / folder / f"20261201_{SUMMARY_MARKER}.csv", content, mtime)


def _uploader(tmp_path: Path) -> AppConfig:
    return AppConfig(
        role="uploader",
        pc_id="field-pc",
        drive_root_folder_id="root",
        state_dir=tmp_path / "up-state",
        source_root=tmp_path / "source",
        group_name="Array_MIC",
        machine_id="HY_MIC_Machine_1",
        log_type_mappings={SOURCE_FOLDER: "3903"},
    )


def _downloader(tmp_path: Path) -> AppConfig:
    return AppConfig(
        role="downloader",
        pc_id="office-pc",
        drive_root_folder_id="root",
        state_dir=tmp_path / "down-state",
        download_root=tmp_path / "downloads",
    )


NOW = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=2)


def test_scan_collects_renamed_split_folders_keyed_by_first_row_time(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _summary(root, "20261201 1", HEADER + _row("00:00:09", "A") + _row("07:01:02", "B"), OLD)
    _summary(root, "20261201-2", HEADER + _row("09:00:00", "C"), OLD)
    _summary(root, "20261201", HEADER + _row("13:51:43", "D"), OLD)
    _summary(root, "20261201 3", HEADER, OLD)  # 헤더만 있음: 첫 행이 생길 때까지 대기

    report = scan_upload_report(_uploader(tmp_path), now=NOW)

    assert sorted(candidate.drive_path for candidate in report.candidates) == [
        f"{DRIVE_DIR}/261201_3903_000009.csv",
        f"{DRIVE_DIR}/261201_3903_090000.csv",
        f"{DRIVE_DIR}/261201_3903_135143.csv",
    ]
    assert {candidate.source_date_yyyymmdd for candidate in report.candidates} == {"20261201"}
    assert report.unstable == 1
    assert report.invalid_name == 0


def test_scan_keeps_only_largest_copy_when_folder_was_copied(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _summary(root, "20261201 1", HEADER + _row("00:00:09", "A"), OLD)
    latest = _summary(root, "20261201", HEADER + _row("00:00:09", "A") + _row("01:00:00", "B"), OLD)

    report = scan_upload_report(_uploader(tmp_path), now=NOW)

    assert [candidate.source_path for candidate in report.candidates] == [latest]
    assert report.duplicate_chunks == 1


def test_renaming_folder_does_not_reupload_and_new_folder_becomes_new_chunk(tmp_path: Path) -> None:
    root = tmp_path / "source"
    drive = FakeDriveAdapter()
    repo = StateRepository(tmp_path / "up-state" / "state.sqlite")
    config = _uploader(tmp_path)
    morning = HEADER + _row("00:00:09", "A") + _row("07:01:02", "B")
    first_path = _summary(root, "20261201", morning, OLD)
    run_upload(config, drive, repo, now=NOW)

    # 작업자가 폴더 이름을 바꾸고, 새 폴더에 오후 생산분이 더 크게 쌓인다.
    first_path.parent.rename(root / SOURCE_FOLDER / "20261201 1")
    afternoon = HEADER + b"".join(_row(f"13:{minute:02d}:00", f"S{minute}") for minute in range(51, 60))
    assert len(afternoon) > len(morning)
    _summary(root, "20261201", afternoon, OLD)
    summary = run_upload(config, drive, repo, now=NOW + timedelta(minutes=30))

    assert summary.conflict_count == 0
    assert drive.files_by_path[f"{DRIVE_DIR}/261201_3903_000009.csv"].content == morning
    assert drive.files_by_path[f"{DRIVE_DIR}/261201_3903_135100.csv"].content == afternoon


def test_upload_does_not_overwrite_drive_file_with_different_larger_content(tmp_path: Path) -> None:
    root = tmp_path / "source"
    drive = FakeDriveAdapter()
    path = f"{DRIVE_DIR}/261201_3903_000009.csv"
    drive.put_file(path, HEADER + _row("00:00:09", "A"))
    _summary(root, "20261201", HEADER + _row("00:00:09", "X") + _row("05:00:00", "Y"), OLD)

    summary = run_upload(_uploader(tmp_path), drive, StateRepository(tmp_path / "s.sqlite"), now=NOW)

    assert summary.conflict_count == 1
    assert drive.files_by_path[path].content == HEADER + _row("00:00:09", "A")


def test_parse_drive_log_path_accepts_chunk_and_daily_names() -> None:
    chunk = parse_drive_log_path(f"{DRIVE_DIR}/261201_3903_135143.csv")
    daily = parse_drive_log_path(f"{DRIVE_DIR}/261201_3903.csv")

    assert chunk is not None and chunk["chunk_start"] == "135143" and chunk["daily_filename"] == "261201_3903.csv"
    assert daily is not None and daily["chunk_start"] == ""
    assert parse_drive_log_path(f"{DRIVE_DIR}/261201_3903_1351.csv") is None
    assert parse_drive_log_path(f"{DRIVE_DIR}/261201_9999_135143.csv") is None


def test_download_merges_chunks_with_legacy_daily_file(tmp_path: Path) -> None:
    drive = FakeDriveAdapter()
    # 예전 버전이 올린 하루치 파일(앞 구간) + 새 버전이 올린 조각들(겹치는 앞 구간 포함)
    drive.put_file(f"{DRIVE_DIR}/261201_3903.csv", HEADER + _row("00:00:09", "A") + _row("07:01:02", "B"))
    drive.put_file(f"{DRIVE_DIR}/261201_3903_000009.csv", HEADER + _row("00:00:09", "A") + _row("07:01:02", "B"))
    drive.put_file(f"{DRIVE_DIR}/261201_3903_135143.csv", HEADER + _row("13:51:43", "D") + _row("23:59:54", "E"))
    config = _downloader(tmp_path)
    repo = StateRepository(tmp_path / "down-state" / "state.sqlite")

    first = run_download(config, drive, repo)
    second = run_download(config, drive, repo)

    date_dir = tmp_path / "downloads" / "Array_MIC" / "3903" / "HY_MIC_Machine_1" / "261201"
    merged = (date_dir / "261201_3903.csv").read_bytes()
    assert first.failed_count == 0 and first.conflict_count == 0
    assert merged == HEADER + _row("00:00:09", "A") + _row("07:01:02", "B") + _row("13:51:43", "D") + _row("23:59:54", "E")
    assert (date_dir / "_parts" / "261201_3903_135143.csv").exists()
    assert second.conflict_count == 0 and second.failed_count == 0


def test_download_remerges_when_chunk_grows(tmp_path: Path) -> None:
    drive = FakeDriveAdapter()
    path = f"{DRIVE_DIR}/261201_3903_135143.csv"
    drive.put_file(path, HEADER + _row("13:51:43", "D"))
    config = _downloader(tmp_path)
    repo = StateRepository(tmp_path / "down-state" / "state.sqlite")
    run_download(config, drive, repo)

    drive.replace_file(path, HEADER + _row("13:51:43", "D") + _row("20:00:00", "E"))
    date_dir = tmp_path / "downloads" / "Array_MIC" / "3903" / "HY_MIC_Machine_1" / "261201"
    merged_file = date_dir / "261201_3903.csv"
    past = merged_file.stat().st_mtime - 10
    os.utime(merged_file, (past, past))
    run_download(config, drive, repo)

    assert merged_file.read_bytes() == HEADER + _row("13:51:43", "D") + _row("20:00:00", "E")


def test_merge_drops_truncated_last_line(tmp_path: Path) -> None:
    parts = tmp_path / "_parts"
    _write(parts / "a.csv", HEADER + _row("01:00:00", "A") + b"2026/12/01 02:00", OLD)

    result = merge_date_dir(tmp_path, "day.csv")

    assert result is not None and result.row_count == 1
    assert (tmp_path / "day.csv").read_bytes() == HEADER + _row("01:00:00", "A")
