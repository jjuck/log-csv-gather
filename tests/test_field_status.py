from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig
from log_csv_gather.field_status import field_status_overview, sync_uploader_statuses
from log_csv_gather.state import StateRepository
from log_csv_gather.web.app import create_app
from log_csv_gather.workflows import run_download
from tests.fakes import FakeDriveAdapter

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


def _status(machine, pc, minutes_ago, failed=0, interval=60):
    return {
        "pc_id": pc,
        "role": "uploader",
        "machine_id": machine,
        "group_name": "Array_MIC",
        "source_profile": "legacy_summary",
        "last_run_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "failed_count": failed,
        "conflict_count": 0,
        "scheduler_interval_minutes": interval,
    }


def test_sync_collects_statuses_and_overview_classifies_them(tmp_path: Path) -> None:
    drive = FakeDriveAdapter()
    drive.upsert_json("status/uploaders/HY_1.json", _status("HY_1", "HY_1", 30))
    drive.upsert_json("status/uploaders/old-pc.json", _status("HY_1", "old-pc", 60 * 48))  # 이름 바꾸기 전 PC
    drive.upsert_json("status/uploaders/SH_2.json", _status("SH_2", "SH_2", 200))
    drive.upsert_json("status/uploaders/SH_3.json", _status("SH_3", "SH_3", 10, failed=2))
    drive.upsert_json("status/uploaders/SH_4.json", _status("SH_4", "SH_4", 60 * 30))

    assert sync_uploader_statuses(tmp_path, drive, NOW) == 5
    overview = field_status_overview(tmp_path, NOW)

    states = {row["machine_id"]: (row["pc_id"], row["state"]) for row in overview["uploaders"]}
    assert states == {
        "HY_1": ("HY_1", "ok"),
        "SH_2": ("SH_2", "late"),
        "SH_3": ("SH_3", "error"),
        "SH_4": ("SH_4", "stopped"),
    }
    assert [row["machine_id"] for row in overview["uploaders"]][0] == "SH_4"


def test_sync_downloads_only_changed_status_files(tmp_path: Path) -> None:
    drive = FakeDriveAdapter()
    drive.upsert_json("status/uploaders/HY_1.json", _status("HY_1", "HY_1", 30))
    sync_uploader_statuses(tmp_path, drive, NOW)

    calls = []
    original = drive.download_file
    drive.download_file = lambda file_id, path: calls.append(file_id) or original(file_id, path)
    sync_uploader_statuses(tmp_path, drive, NOW)
    assert calls == []

    drive.replace_file("status/uploaders/HY_1.json", b'{"pc_id": "HY_1", "machine_id": "HY_1", "failed_count": 1}')
    sync_uploader_statuses(tmp_path, drive, NOW)
    assert len(calls) == 1
    assert field_status_overview(tmp_path, NOW)["uploaders"][0]["failed_count"] == 1


def test_download_run_refreshes_field_status_and_api_serves_it(tmp_path: Path) -> None:
    drive = FakeDriveAdapter()
    drive.upsert_json("status/uploaders/HY_1.json", _status("HY_1", "HY_1", 5))
    config = AppConfig(
        role="downloader",
        pc_id="mgmt",
        drive_root_folder_id="root",
        state_dir=tmp_path / "state",
        download_root=tmp_path / "downloads",
    )
    (tmp_path / "downloads").mkdir()
    run_download(config, drive, StateRepository(config.state_dir / "state.sqlite"), now=NOW, retry_wait_seconds=0)

    client = TestClient(create_app(config, config_path=tmp_path / "c.yaml", port=1))
    rows = client.get("/api/field-status").json()["uploaders"]
    assert [row["machine_id"] for row in rows] == ["HY_1"]
