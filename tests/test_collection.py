from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from log_csv_gather.cli import _record_cli_run
from log_csv_gather.collection import collection_overview, summarize_rows
from log_csv_gather.config import AppConfig
from log_csv_gather.state import StateRepository
from log_csv_gather.workflows import RunSummary

HEADER = b"Time,Overall TestResult\r\n,,,,,Lower Limit\r\n,,,,,Upper Limit\r\n"


def _row(day: str, time: str, serial: str) -> bytes:
    return f"2026/12/{day} {time},Pass,SN,{serial}\r\n".encode("ascii")


def _write(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    old = (datetime.now() - timedelta(hours=1)).timestamp()
    os.utime(path, (old, old))
    return path


def test_summarize_rows_reports_segments_and_long_gaps(tmp_path: Path) -> None:
    morning = _write(tmp_path / "a.csv", HEADER + _row("01", "00:00:09", "A") + _row("01", "07:01:02", "B"))
    afternoon = _write(tmp_path / "b.csv", HEADER + _row("01", "13:51:43", "C") + _row("01", "13:55:00", "D"))
    duplicate = _write(tmp_path / "c.csv", HEADER + _row("01", "00:00:09", "A"))

    summary = summarize_rows([morning, afternoon, duplicate], gap_minutes=120)

    assert summary["rows"] == 4
    assert summary["first_time"] == "00:00" and summary["last_time"] == "13:55"
    assert summary["gaps"] == [[0, 421], [421, 831]]
    assert summary["segments"] == [[0, 0], [421, 421], [831, 835]]


def test_uploader_overview_combines_split_folders_and_tracks_pending_uploads(tmp_path: Path) -> None:
    source = tmp_path / "source" / "HM-3903-011 Test data"
    first = _write(source / "20261201 1" / "20261201_总数据.csv", HEADER + _row("01", "00:00:09", "A"))
    _write(source / "20261201" / "20261201_总数据.csv", HEADER + _row("01", "13:51:43", "B"))
    config = AppConfig(
        role="uploader",
        pc_id="pc",
        drive_root_folder_id="root",
        state_dir=tmp_path / "state",
        source_root=tmp_path / "source",
        group_name="Array_MIC",
        machine_id="HY1",
        log_type_mappings={"HM-3903-011 Test data": "3903"},
    )
    repo = StateRepository(config.state_dir / "state.sqlite")
    from log_csv_gather.state import UploadRecord

    repo.upsert_upload(
        UploadRecord(
            source_path=str(first),
            drive_file_id="id",
            drive_path="logs/x",
            group_name="Array_MIC",
            log_type="3903",
            machine_id="HY1",
            source_date_yyyymmdd="20261201",
            target_date_yymmdd="261201",
            source_size=first.stat().st_size,
            source_mtime=first.stat().st_mtime,
            content_hash="h",
            status="uploaded",
        )
    )

    overview = collection_overview(config, days=7)

    assert overview["dates"] == ["261201"]
    [entry] = overview["entries"]
    assert entry["parts"] == 2
    assert entry["pending_parts"] == 1
    assert entry["rows"] == 2
    assert entry["gaps"] == [[0, 831]]


def test_collection_api_reads_downloaded_daily_files(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    date_dir = tmp_path / "downloads" / "Array_MIC" / "3903" / "HY1" / "261201"
    _write(date_dir / "261201_3903.csv", HEADER + _row("01", "08:00:00", "A") + _row("01", "09:00:00", "B"))
    _write(date_dir / "_parts" / "261201_3903_080000.csv", HEADER + _row("01", "08:00:00", "A"))
    _write(date_dir / "_parts" / "261201_3903_090000.csv", HEADER + _row("01", "09:00:00", "B"))
    config = AppConfig(
        role="downloader",
        pc_id="office",
        drive_root_folder_id="root",
        state_dir=tmp_path / "state",
        download_root=tmp_path / "downloads",
    )
    client = TestClient(create_app(config, config_path=tmp_path / "config.yaml", port=8765))

    payload = client.get("/api/collection?days=7").json()

    [entry] = payload["entries"]
    assert entry["machine"] == "HY1" and entry["log_type"] == "3903"
    assert entry["rows"] == 2 and entry["parts"] == 2
    assert entry["first_time"] == "08:00" and entry["last_time"] == "09:00"


def test_scheduled_cli_run_is_recorded_for_dashboard(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")
    summary = RunSummary(processed_count=3, success_count=2, skipped_count=1)

    _record_cli_run(repo, "upload-once", summary, "2026-12-10T00:00:00+00:00")

    record = repo.get_action_result("upload-once")
    assert record is not None
    assert record.status == "succeeded"
    assert record.tone == "green"
    assert record.payload["source"] == "scheduler"
    assert record.payload["success_count"] == 2
    assert record.ended_at is not None


def test_summarize_rows_reuses_result_until_file_changes(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(b"Time,x\r\n2026/12/01 08:00:00,1\r\n")
    first = summarize_rows([path])
    assert summarize_rows([path]) is first

    with path.open("ab") as file:
        file.write(b"2026/12/01 09:00:00,1\r\n")
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000))
    assert summarize_rows([path])["rows"] == 2
