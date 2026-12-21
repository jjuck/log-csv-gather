"""RANC 검사기가 X/Y/Z를 SN 기준으로 묶어 쓰는 merged/<날짜>/<날짜>_RANC_XYZ.csv 업로드."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from log_csv_gather.config import AppConfig
from log_csv_gather.scanner import ranc_merged_header, scan_upload_report
from log_csv_gather.state import StateRepository
from log_csv_gather.workflows import run_download, run_upload
from tests.fakes import FakeDriveAdapter

NOW = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=1)
BOM = b"\xef\xbb\xbf"
XYZ_HEADER = BOM + ",".join(ranc_merged_header()).encode("utf-8") + b"\r\n"
X_HEADER = b"Timestamp,SN,dBFS,Vrms,LSB,SENS,g,Judgement,Noise_Level\r\n"
XYZ_PATH = "logs/ANCR_Sensor/XYZ/ranc-01/260731/260731_XYZ.csv"
X_PATH = "logs/ANCR_Sensor/X/ranc-01/260731/260731_X.csv"


def _write(path: Path, content: bytes, mtime: datetime = OLD) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))


def _uploader(tmp_path: Path) -> AppConfig:
    return AppConfig(
        role="uploader",
        pc_id="ranc-01",
        drive_root_folder_id="root",
        state_dir=tmp_path / "state",
        source_profile="ranc_daily",
        source_root=tmp_path / "out",
        group_name="ANCR_Sensor",
        machine_id="ranc-01",
    )


def _xyz_rows(*rows: str) -> bytes:
    return XYZ_HEADER + b"".join(row.encode("utf-8") + b"\r\n" for row in rows)


def test_scan_picks_up_merged_xyz_with_bom_and_rejects_missing_bom(tmp_path: Path) -> None:
    config = _uploader(tmp_path)
    _write(config.source_root / "merged" / "260731" / "260731_RANC_XYZ.csv", _xyz_rows("SN1" + ",x" * 24))
    _write(config.source_root / "merged" / "260730" / "260730_RANC_XYZ.csv", XYZ_HEADER[len(BOM):])
    _write(config.source_root / "merged" / "260731" / "260731_RANC_XYZ.state.json", b"{}")

    report = scan_upload_report(config, now=NOW)

    assert [(c.log_type, c.drive_path) for c in report.candidates] == [("XYZ", XYZ_PATH)]
    assert report.invalid_content == 1


def test_rewritten_xyz_replaces_drive_and_local_copy_while_x_stays_append_only(tmp_path: Path) -> None:
    config = _uploader(tmp_path)
    xyz = config.source_root / "merged" / "260731" / "260731_RANC_XYZ.csv"
    x = config.source_root / "X" / "260731" / "260731_RANC_X.csv"
    _write(xyz, _xyz_rows("SN1,first-test" + ",a" * 23, "SN2" + ",b" * 24))
    _write(x, X_HEADER + b"2026-07-31T08:00:00,SN1,1,2,3,4,5,OK,6\r\n")
    drive = FakeDriveAdapter()
    repo = StateRepository(config.state_dir / "state.sqlite")
    assert run_upload(config, drive, repo, now=NOW, retry_wait_seconds=0).success_count == 2

    down = AppConfig(role="downloader", pc_id="mgmt", drive_root_folder_id="root",
                     state_dir=tmp_path / "dstate", download_root=tmp_path / "dl")
    down.download_root.mkdir()
    down_repo = StateRepository(down.state_dir / "state.sqlite")
    run_download(down, drive, down_repo, now=NOW, retry_wait_seconds=0)

    # 재검사로 SN1 행이 바뀌어 XYZ가 더 짧게 다시 쓰이고, X 원본도 (비정상적으로) 덧붙기가 아니게 바뀐 경우.
    rewritten = _xyz_rows("SN1,retest" + ",c" * 23, "SN2" + ",b" * 24)
    assert len(rewritten) < xyz.stat().st_size
    later = OLD + timedelta(minutes=30)
    _write(xyz, rewritten, later)
    _write(x, X_HEADER + b"2026-07-31T08:00:00,SN9,1,2,3,4,5,NG,6,extra\r\n", later)

    summary = run_upload(config, drive, repo, now=NOW, retry_wait_seconds=0)

    assert drive.files_by_path[XYZ_PATH].content == rewritten
    assert summary.conflict_count == 1  # X는 앞부분이 달라 갱신하지 않는다.
    assert drive.files_by_path[X_PATH].content != x.read_bytes()

    result = run_download(down, drive, down_repo, now=NOW, retry_wait_seconds=0)
    local_xyz = down.download_root / "ANCR_Sensor" / "XYZ" / "ranc-01" / "260731" / "260731_XYZ.csv"
    assert local_xyz.read_bytes() == rewritten
    assert result.conflict_count == 0


def test_scan_reads_flat_xyz_axis_files_and_old_dated_ones(tmp_path: Path) -> None:
    """RANC 검사기 2026-12-19 버전: X/Y/Z는 날짜 폴더 없이 <종류>/<YYMMDD>_RANC_<종류>.csv. merged는 날짜 폴더 유지."""
    config = _uploader(tmp_path)
    out = config.source_root
    _write(out / "X" / "260730" / "260730_RANC_X.csv", X_HEADER + b"t,SN0,1,1,1,1,1,OK,1\r\n")
    _write(out / "X" / "260731_RANC_X.csv", X_HEADER + b"t,SN1,1,1,1,1,1,OK,1\r\n")
    _write(out / "Y" / "260731_RANC_Y.csv", X_HEADER + b"t,SN1,2,2,2,2,2,OK,2\r\n")
    _write(out / "X" / "260802_RANC_X.csv", X_HEADER + b"t,SN9,1,1,1,1,1,OK,1\r\n")  # 오늘(ICT 기준): 내일 올림
    _write(out / "X" / "notes.csv", b"x\r\n")

    report = scan_upload_report(config, now=NOW)

    assert sorted(c.drive_path for c in report.candidates) == [
        "logs/ANCR_Sensor/X/ranc-01/260730/260730_X.csv",
        X_PATH,
        "logs/ANCR_Sensor/Y/ranc-01/260731/260731_Y.csv",
    ]
    assert (report.current_day, report.invalid_name) == (1, 1)


def test_day_split_between_dated_and_flat_files_is_uploaded_as_one(tmp_path: Path) -> None:
    """검사기를 바꾼 날은 오전 행이 날짜 폴더, 오후 행이 새 위치에 있다. 한 파일로 이어 붙여 올린다."""
    config = _uploader(tmp_path)
    out = config.source_root
    _write(out / "X" / "260731" / "260731_RANC_X.csv", X_HEADER + b"am,SN1,1,1,1,1,1,OK,1\r\n")
    _write(out / "X" / "260731_RANC_X.csv", X_HEADER + b"pm,SN2,1,1,1,1,1,OK,1\r\n")
    drive = FakeDriveAdapter()
    repo = StateRepository(tmp_path / "state" / "state.sqlite")

    first = run_upload(config, drive, repo, now=NOW)
    second = run_upload(config, drive, repo, now=NOW)

    assert drive.files_by_path[X_PATH].content == X_HEADER + b"am,SN1,1,1,1,1,1,OK,1\r\npm,SN2,1,1,1,1,1,OK,1\r\n"
    assert (first.success_count, second.success_count, second.skipped_count) == (1, 0, 1)
