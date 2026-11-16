from pathlib import Path
from tempfile import TemporaryDirectory

from log_csv_gather.state import ActionResult, DownloadRecord, StateRepository, UploadRecord, reset_state_database


def test_upload_state_skips_uploaded_and_reevaluates_failed_and_conflict(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")

    uploaded = UploadRecord(
        source_path="E:/PAS Test data/20260401/20260401_总数据.csv",
        drive_file_id="drive-1",
        drive_path="logs/Array_MIC/PAS/성능검사기_1/260401/260401_PAS.csv",
        group_name="Array_MIC",
        log_type="PAS",
        machine_id="성능검사기_1",
        source_date_yyyymmdd="20260401",
        target_date_yymmdd="260401",
        source_size=3,
        source_mtime=100.0,
        content_hash="md5-a",
        status="uploaded",
    )
    repo.upsert_upload(uploaded)
    assert repo.should_process_upload(uploaded.drive_path, uploaded.source_size, uploaded.content_hash) is False

    repo.upsert_upload(uploaded.with_status("failed", last_error="network"))
    assert repo.should_process_upload(uploaded.drive_path, uploaded.source_size, uploaded.content_hash) is True

    # conflict는 원본이 Drive 사본보다 커졌을 수 있으므로 매 실행마다 다시 판단한다.
    repo.upsert_upload(uploaded.with_status("conflict", last_error="different content"))
    assert repo.should_process_upload(uploaded.drive_path, uploaded.source_size, uploaded.content_hash) is True


def test_upload_state_skips_hash_when_uploaded_metadata_is_unchanged(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")
    uploaded = UploadRecord(
        source_path="C:/Current_Mes_SW/logs/Digital/260730/260730_Current_Digital.csv",
        drive_file_id="drive-1",
        drive_path="logs/Current_Mes/Digital/current-mes-01/260730/260730_Digital.csv",
        group_name="Current_Mes",
        log_type="Digital",
        machine_id="current-mes-01",
        source_date_yyyymmdd="20260730",
        target_date_yymmdd="260730",
        source_size=123,
        source_mtime=456.5,
        content_hash="hash",
        status="uploaded",
    )
    repo.upsert_upload(uploaded)

    assert repo.should_hash_upload(uploaded.drive_path, 123, 456.5) is False
    assert repo.should_hash_upload(uploaded.drive_path, 124, 456.5) is True
    assert repo.should_hash_upload("logs/new.csv", 123, 456.5) is True

    repo.upsert_upload(uploaded.with_status("failed", last_error="network"))
    assert repo.should_hash_upload(uploaded.drive_path, 123, 456.5) is True

    repo.upsert_upload(uploaded.with_status("conflict", last_error="different content"))
    assert repo.should_hash_upload(uploaded.drive_path, 123, 456.5) is True


def test_state_connections_release_database_for_immediate_windows_cleanup(tmp_path: Path) -> None:
    with TemporaryDirectory(dir=tmp_path) as temp_dir:
        db_path = Path(temp_dir) / "state.sqlite"
        repo = StateRepository(db_path)
        assert repo.count_by_status("uploads") == {}
        moved_path = db_path.with_name("state-moved.sqlite")
        db_path.replace(moved_path)
        assert moved_path.exists()


def test_download_state_skips_downloaded_and_reevaluates_failed_and_conflict(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")

    downloaded = DownloadRecord(
        drive_file_id="drive-1",
        drive_path="logs/Array_MIC/PAS/성능검사기_1/260401/260401_PAS.csv",
        local_path=str(tmp_path / "Array_MIC" / "PAS" / "성능검사기_1" / "260401" / "260401_PAS.csv"),
        group_name="Array_MIC",
        log_type="PAS",
        machine_id="성능검사기_1",
        target_date_yymmdd="260401",
        drive_size=3,
        drive_mtime="2026-06-18T10:00:00Z",
        content_hash="md5-a",
        status="downloaded",
    )
    repo.upsert_download(downloaded)
    assert repo.should_process_download(downloaded.drive_file_id, downloaded.drive_size, downloaded.content_hash) is False

    repo.upsert_download(downloaded.with_status("failed", last_error="network"))
    assert repo.should_process_download(downloaded.drive_file_id, downloaded.drive_size, downloaded.content_hash) is True

    # conflict는 Drive 파일이 갱신되어 다시 받아야 할 수 있으므로 매 실행마다 다시 판단한다.
    repo.upsert_download(downloaded.with_status("conflict", last_error="different content"))
    assert repo.should_process_download(downloaded.drive_file_id, downloaded.drive_size, downloaded.content_hash) is True


def test_action_result_is_persisted_by_action_name(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.sqlite")

    repo.upsert_action_result(
        ActionResult(
            action="upload-once",
            status="succeeded",
            tone="green",
            message="uploaded all files",
            payload={"processed_count": 2, "success_count": 2},
            started_at="2026-06-25T01:00:00+00:00",
            ended_at="2026-06-25T01:00:05+00:00",
        )
    )
    repo.upsert_action_result(
        ActionResult(
            action="upload-once",
            status="succeeded",
            tone="yellow",
            message="retryable failures remain",
            payload={"processed_count": 2, "failed_count": 1},
            started_at="2026-06-25T02:00:00+00:00",
            ended_at="2026-06-25T02:00:07+00:00",
            error="network timeout",
        )
    )

    result = repo.get_action_result("upload-once")

    assert result is not None
    assert result.action == "upload-once"
    assert result.tone == "yellow"
    assert result.payload["failed_count"] == 1
    assert result.error == "network timeout"
    assert [item.action for item in repo.list_action_results()] == ["upload-once"]


def test_reset_state_database_backs_up_existing_db_and_recreates_empty_state(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    repo = StateRepository(db_path)
    upload = UploadRecord(
        source_path="E:/PAS Test data/20260401/20260401_总数据.csv",
        drive_file_id="drive-1",
        drive_path="logs/Array_MIC/PAS/성능검사기_1/260401/260401_PAS.csv",
        group_name="Array_MIC",
        log_type="PAS",
        machine_id="성능검사기_1",
        source_date_yyyymmdd="20260401",
        target_date_yymmdd="260401",
        source_size=3,
        source_mtime=100.0,
        content_hash="md5-a",
        status="uploaded",
    )
    repo.upsert_upload(upload)
    repo.upsert_action_result(
        ActionResult(
            action="upload-once",
            status="succeeded",
            tone="green",
            message="uploaded",
            payload={"success_count": 1},
        )
    )

    result = reset_state_database(db_path)

    assert result["state_db"] == str(db_path)
    assert result["reset"] is True
    assert result["backup_path"] is not None
    backup_repo = StateRepository(Path(str(result["backup_path"])))
    assert backup_repo.count_by_status("uploads") == {"uploaded": 1}
    reset_repo = StateRepository(db_path)
    assert reset_repo.count_by_status("uploads") == {}
    assert reset_repo.count_by_status("downloads") == {}
    assert reset_repo.list_action_results() == []
