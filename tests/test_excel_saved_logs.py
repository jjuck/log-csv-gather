"""작업자가 로그 CSV를 엑셀로 열고 Ctrl+S로 저장한 경우.

엑셀은 파일 전체를 다시 쓴다: 시각은 `12/1/2026 1:59`(초 없음), 중국어 항목명은 `????`, 탭이 든 칸은 따옴표,
숫자는 끝자리 0이 빠진다. 내용만 지운 행은 `,,,,` 로 남는다. 저장 뒤 검사기가 이어 쓴 행은 다시 원래 형식이다.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig
from log_csv_gather.merge import merge_date_dir
from log_csv_gather.scanner import FIRST_ROW_SCAN_BYTES, SUMMARY_MARKER, read_first_row_time, scan_upload_report
from log_csv_gather.state import ExcelNotice, StateRepository, UploadRecord
from log_csv_gather.web.app import create_app
from log_csv_gather.workflows import run_download, run_upload

from tests.fakes import FakeDriveAdapter

SOURCE_FOLDER = "LITE Test data"
LABEL = "\u626b\u7801".encode("gbk")  # 扫码
HEADER = b"Time,Overall TestResult,Result Info:\r\n,,,,,Lower Limit,-26.750\r\n,,,,,Upper Limit,-16.750\r\n"
EXCEL_HEADER = b"Time,Overall TestResult,Result Info:\r\n,,,,,Lower Limit,-26.8\r\n,,,,,Upper Limit,-16.8\r\n"
DRIVE_DIR = "logs/Array_MIC/LITE/SH_MIC_Machine_2/261201"
NOW = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=2)


def _row(time: str, serial: str, value: str = "-21.500") -> bytes:
    return b"2026/12/01 " + time.encode() + b",Pass," + LABEL + b"-Serial Number," + serial.encode() + b"\t,FR,Pass," + value.encode() + b"\r\n"


def _excel_row(time: str, serial: str, value: str = "-21.5") -> bytes:
    return b"12/1/2026 " + time.encode() + b',Pass,????-Serial Number,"' + serial.encode() + b'\t",FR,Pass,' + value.encode() + b"\r\n"


def _write(path: Path, content: bytes, mtime: datetime = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def _summary(root: Path, folder: str, content: bytes) -> Path:
    return _write(root / SOURCE_FOLDER / folder / f"20261201_{SUMMARY_MARKER}.csv", content)


def _uploader(tmp_path: Path) -> AppConfig:
    return AppConfig(
        role="uploader",
        pc_id="SH_MIC_PC_2",
        drive_root_folder_id="root",
        state_dir=tmp_path / "up-state",
        source_root=tmp_path / "source",
        group_name="Array_MIC",
        machine_id="SH_MIC_Machine_2",
        log_type_mappings={SOURCE_FOLDER: "LITE"},
    )


def _many_excel_rows(count: int) -> bytes:
    # 실제 파일처럼 한 행에 측정값이 많아, 엑셀 행만으로 앞부분 읽기 범위를 넘긴다.
    return b"".join(
        _excel_row(f"{1 + (i // 60) % 14}:{i % 60:02d}", f"S{i:05d}", "-21.5" + ",-20.1" * 20) for i in range(count)
    )


def test_first_row_time_reads_past_excel_rows_to_first_original_row(tmp_path: Path) -> None:
    excel_part = _many_excel_rows(3000)
    assert len(excel_part) > FIRST_ROW_SCAN_BYTES
    path = _write(tmp_path / "a.csv", EXCEL_HEADER + excel_part + _row("16:16:08", "NEW"))

    assert read_first_row_time(path) == ("161608", True, 3000)


def test_first_row_time_falls_back_to_excel_time_when_no_original_rows(tmp_path: Path) -> None:
    path = _write(tmp_path / "a.csv", EXCEL_HEADER + _excel_row("1:59", "A") + _excel_row("2:00", "B") + b",,,,,,\r\n" * 5)

    assert read_first_row_time(path) == ("015900", True, 2)


def test_header_only_file_is_still_deferred(tmp_path: Path) -> None:
    path = _write(tmp_path / "a.csv", HEADER + b",,,,\r\n")

    assert read_first_row_time(path) == (None, True, 0)


def test_scan_uploads_excel_saved_files_instead_of_deferring_them(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _summary(root, "20261201", EXCEL_HEADER + _many_excel_rows(3000) + _row("16:16:08", "NEW"))
    _summary(root, "20261201 - 1", EXCEL_HEADER + _excel_row("1:59", "A") + b",,,,,,\r\n" * 3)

    report = scan_upload_report(_uploader(tmp_path), now=NOW)

    assert report.unstable == 0
    assert sorted((candidate.drive_path, candidate.excel_rows) for candidate in report.candidates) == [
        (f"{DRIVE_DIR}/261201_LITE_015900.csv", 1),
        (f"{DRIVE_DIR}/261201_LITE_161608.csv", 3000),
    ]


def test_merge_prefers_original_rows_and_keeps_excel_only_rows(tmp_path: Path) -> None:
    parts = tmp_path / "_parts"
    # 엑셀 저장 전에 정시 업로드로 올라간 원래 행
    _write(parts / "261201_LITE_015912.csv", HEADER + _row("01:59:12", "A") + _row("02:00:31", "", "-20.450"))
    # 엑셀로 저장된 파일: A와 시리얼 없는 행은 중복, C는 원래 행이 없음, 뒤에 검사기가 이어 쓴 D
    _write(
        parts / "261201_LITE_161608.csv",
        EXCEL_HEADER
        + _excel_row("1:59", "A")
        + _excel_row("2:00", "", "-20.45")
        + _excel_row("2:05", "C")
        + b",,,,,,,\r\n" * 3
        + _row("16:16:08", "D"),
    )

    result = merge_date_dir(tmp_path, "day.csv")

    expected = (
        HEADER
        + _row("01:59:12", "A")
        + _row("02:00:31", "", "-20.450")
        + b'2026/12/01 02:05:00,Pass,????-Serial Number,"C\t",FR,Pass,-21.5\r\n'
        + _row("16:16:08", "D")
    )
    assert (tmp_path / "day.csv").read_bytes() == expected
    assert result is not None and (result.excel_rows_kept, result.excel_rows_dropped) == (1, 2)

    # 다시 합쳐도 같고, 나중에 C의 원래 행이 들어오면 바꿔 둔 엑셀 행을 버린다.
    later = (tmp_path / "day.csv").stat().st_mtime - 10
    os.utime(tmp_path / "day.csv", (later, later))
    merge_date_dir(tmp_path, "day.csv")
    assert (tmp_path / "day.csv").read_bytes() == expected
    _write(parts / "261201_LITE_020541.csv", HEADER + _row("02:05:41", "C"))
    merge_date_dir(tmp_path, "day.csv")
    assert (tmp_path / "day.csv").read_bytes() == (
        HEADER + _row("01:59:12", "A") + _row("02:00:31", "", "-20.450") + _row("02:05:41", "C") + _row("16:16:08", "D")
    )


def test_converted_row_without_quotes_is_replaced_when_original_arrives(tmp_path: Path) -> None:
    parts = tmp_path / "_parts"
    _write(parts / "261201_LITE_015900.csv", HEADER + b"12/1/2026 1:59,Pass,SN,A\r\n")
    merge_date_dir(tmp_path, "day.csv")
    assert (tmp_path / "day.csv").read_bytes() == HEADER + b"2026/12/01 01:59:00,Pass,SN,A\r\n"

    _write(parts / "261201_LITE_015912.csv", HEADER + b"2026/12/01 01:59:12,Pass,SN,A\r\n")
    merge_date_dir(tmp_path, "day.csv")

    assert (tmp_path / "day.csv").read_bytes() == HEADER + b"2026/12/01 01:59:12,Pass,SN,A\r\n"


def test_upload_then_download_end_to_end(tmp_path: Path) -> None:
    root = tmp_path / "source"
    drive = FakeDriveAdapter()
    up_repo = StateRepository(tmp_path / "up-state" / "state.sqlite")
    config = _uploader(tmp_path)
    source = _summary(root, "20261201", HEADER + _row("01:59:12", "A"))
    run_upload(config, drive, up_repo, now=NOW)

    _write(source, EXCEL_HEADER + _excel_row("1:59", "A") + _row("16:16:08", "D"))
    summary = run_upload(config, drive, up_repo, now=NOW)
    assert (summary.conflict_count, summary.failed_count) == (0, 0)

    down = AppConfig(role="downloader", pc_id="pc", drive_root_folder_id="root", state_dir=tmp_path / "down",
                     download_root=tmp_path / "downloads")
    run_download(down, drive, StateRepository(tmp_path / "down" / "state.sqlite"))
    merged = tmp_path / "downloads" / "Array_MIC" / "LITE" / "SH_MIC_Machine_2" / "261201" / "261201_LITE.csv"
    assert merged.read_bytes() == HEADER + _row("01:59:12", "A") + _row("16:16:08", "D")
    assert [notice.excel_rows for notice in up_repo.list_excel_notices()] == [1]


def _notice(path: str, rows: int) -> ExcelNotice:
    return ExcelNotice(path, f"{DRIVE_DIR}/x.csv", "LITE", "SH_MIC_Machine_2", "261201", rows, "2026-12-01T00:00:00")


def test_excel_notice_ack_hides_until_saved_again(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")
    repo.sync_excel_notices([_notice("a.csv", 10), _notice("b.csv", 5)])
    assert repo.ack_excel_notice("a.csv") is True
    assert [notice.source_path for notice in repo.list_excel_notices()] == ["b.csv"]

    repo.sync_excel_notices([_notice("a.csv", 10), _notice("b.csv", 5)])  # 검사기가 뒤에 행을 붙여도 그대로
    assert [notice.source_path for notice in repo.list_excel_notices()] == ["b.csv"]

    repo.sync_excel_notices([_notice("a.csv", 25)])  # 다시 엑셀로 저장됨, b는 사라짐
    assert [notice.source_path for notice in repo.list_excel_notices()] == ["a.csv"]
    assert repo.ack_excel_notice("missing.csv") is False


def test_retire_legacy_conflicts_keeps_chunk_conflicts(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")
    for name in ("261104_PAS.csv", "261104_3903.csv", "261104_PAS_011500.csv"):
        repo.upsert_upload(
            UploadRecord(
                source_path=name, drive_file_id=None, drive_path=f"logs/a/{name}", group_name="g", log_type="PAS",
                machine_id="m", source_date_yyyymmdd="20261104", target_date_yymmdd="261104", source_size=1,
                source_mtime=1.0, content_hash="h", status="conflict",
            )
        )

    assert repo.retire_legacy_conflicts() == 2
    assert [record.drive_path for record in repo.list_by_status("uploads", "conflict")] == ["logs/a/261104_PAS_011500.csv"]


def test_status_api_lists_notices_and_ack_endpoint(tmp_path: Path) -> None:
    config = _uploader(tmp_path)
    StateRepository(config.state_dir / "state.sqlite").sync_excel_notices([_notice("C:\\log\\a.csv", 3)])
    client = TestClient(create_app(config, config_path=tmp_path / "c.yaml", port=1))

    notices = client.get("/api/status?details=true").json()["excel_notices"]
    assert [(notice["source_path"], notice["excel_rows"]) for notice in notices] == [("C:\\log\\a.csv", 3)]
    assert client.post("/api/excel-notices/ack", json={"source_path": "C:\\log\\a.csv"}).json()["acknowledged"] is True
    assert client.get("/api/status?details=true").json()["excel_notices"] == []
    assert client.post("/api/excel-notices/ack", json={"source_path": "nope"}).status_code == 404
