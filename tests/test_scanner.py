import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from log_csv_gather.config import AppConfig
from log_csv_gather.scanner import (
    expected_source_folders,
    scan_upload_candidates,
    scan_upload_report,
)

CURRENT_MES_HEADER = (
    "datetime,SN,result,raw_current,current_mA,type,spec,Vop\r\n".encode("utf-8-sig")
)
RANC_HEADER = (
    "Timestamp,Input_Filename,dBFS,Vrms,LSB,SENS,g,Judgement,Noise_Level\r\n".encode("utf-8")
)


def _write_file(path: Path, content: bytes, mtime: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    ts = mtime.timestamp()
    os.utime(path, (ts, ts))


def test_scanner_selects_only_stable_summary_csvs_and_builds_drive_path(tmp_path: Path) -> None:
    now = datetime(2026, 6, 18, 10, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=10)
    recent = now - timedelta(minutes=1)

    _write_file(tmp_path / "PAS Test data" / "20260401" / "20260401_总数据.csv", b"pas", old)
    _write_file(tmp_path / "PAS Test data" / "20260401" / "20260401_MIC1数据.csv", b"mic1", old)
    _write_file(tmp_path / "PAS Test data" / "20260401" / "20260401_MIC2数据.csv", b"mic2", old)
    _write_file(tmp_path / "PAS Test data" / "bad-date" / "bad_总数据.csv", b"bad", old)
    _write_file(tmp_path / "Unknown Test data" / "20260401" / "20260401_总数据.csv", b"unknown", old)
    _write_file(tmp_path / "fail" / "20260401" / "20260401_总数据.csv", b"fail", old)
    _write_file(tmp_path / "LITE Test data" / "20260401" / "20260401_总数据.csv", b"recent", recent)
    _write_file(tmp_path / "SMIC_Test data" / "20260401" / "20260401_总数据.csv", b"smic", old)

    config = AppConfig(
        role="uploader",
        pc_id="field-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_root=tmp_path,
        group_name="Array_MIC",
        machine_id="성능검사기_1",
    )

    report = scan_upload_report(config, now=now)
    candidates = report.candidates

    assert [candidate.drive_path for candidate in candidates] == [
        "logs/Array_MIC/PAS/성능검사기_1/260401/260401_PAS.csv",
        "logs/Array_MIC/SMIC/성능검사기_1/260401/260401_SMIC.csv",
    ]
    assert candidates[0].source_date_yyyymmdd == "20260401"
    assert candidates[0].target_date_yymmdd == "260401"
    assert candidates[0].log_type == "PAS"
    assert report.invalid_name == 1


def test_current_mes_profile_selects_only_closed_stable_exact_daily_files(tmp_path: Path) -> None:
    now = datetime(2026, 7, 31, 18, 0, tzinfo=timezone.utc)  # 2026-08-01 01:00 ICT
    old = now - timedelta(minutes=10)
    recent = now - timedelta(minutes=1)

    _write_file(
        tmp_path / "Digital" / "260731" / "260731_Current_Digital.csv",
        CURRENT_MES_HEADER,
        old,
    )
    _write_file(
        tmp_path / "Analog" / "260731" / "260731_Current_Analog.csv",
        CURRENT_MES_HEADER,
        recent,
    )
    _write_file(
        tmp_path / "ANCRMIC" / "260801" / "260801_Current_ANCRMIC.csv",
        CURRENT_MES_HEADER,
        old,
    )
    _write_file(tmp_path / "ANCRSensor" / "260730" / "260730_Current_ANCRSensor-extra.csv", b"wrong", old)
    _write_file(tmp_path / "Digital" / "260730" / "260730_current_Digital.csv", b"wrong-case", old)
    _write_file(tmp_path / "Digital" / "260731" / "260731_Current_Analog.csv", b"wrong-type", old)
    _write_file(tmp_path / "Digital" / "991332" / "991332_Current_Digital.csv", b"invalid-date", old)

    config = AppConfig(
        role="uploader",
        pc_id="current-mes-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="current_mes_daily",
        source_root=tmp_path,
        group_name="Current_Mes",
        machine_id="current-mes-01",
    )

    candidates = scan_upload_candidates(config, now=now)

    assert [candidate.drive_path for candidate in candidates] == [
        "logs/Current_Mes/Digital/current-mes-01/260731/260731_Digital.csv"
    ]
    assert candidates[0].source_date_yyyymmdd == "20260731"
    assert candidates[0].target_date_yymmdd == "260731"
    assert candidates[0].source_path.name == "260731_Current_Digital.csv"
    assert expected_source_folders(config) == ["Digital", "Analog", "ANCRMIC", "ANCRSensor"]


def test_ranc_profile_selects_closed_files_for_each_group_and_allows_missing_folders(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=10)

    _write_file(tmp_path / "X" / "260731" / "260731_RANC_X.csv", RANC_HEADER, old)
    _write_file(tmp_path / "Z" / "260801" / "260801_RANC_Z.csv", RANC_HEADER, old)
    _write_file(tmp_path / "X" / "260802" / "260802_RANC_X.csv", RANC_HEADER, old)
    _write_file(tmp_path / "Z" / "260731" / "260731_RANC_Y.csv", b"wrong-group", old)
    _write_file(tmp_path / "Z" / "20260731" / "20260731_RANC_Z.csv", b"long-date", old)

    config = AppConfig(
        role="uploader",
        pc_id="ranc-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="ranc_daily",
        source_root=tmp_path,
        group_name="ANCR_Sensor",
        machine_id="ranc-01",
    )

    candidates = scan_upload_candidates(config, now=now)

    assert [candidate.drive_path for candidate in candidates] == [
        "logs/ANCR_Sensor/X/ranc-01/260731/260731_X.csv",
        "logs/ANCR_Sensor/Z/ranc-01/260801/260801_Z.csv",
    ]
    assert [candidate.source_date_yyyymmdd for candidate in candidates] == [
        "20260731",
        "20260801",
    ]
    assert expected_source_folders(config) == ["X", "Y", "Z", "merged"]


def test_expected_source_folders_preserves_legacy_mapping_behavior(tmp_path: Path) -> None:
    config = AppConfig(
        role="uploader",
        pc_id="field-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_root=tmp_path,
        group_name="Array_MIC",
        machine_id="machine-1",
        log_type_mappings={"B": "type-b", "fail": "ignored", "A": "type-a"},
        ignore_dirs=["fail"],
    )

    assert expected_source_folders(config) == ["A", "B"]


def test_daily_scan_report_counts_deferred_and_ignored_files(tmp_path: Path) -> None:
    now = datetime(2026, 7, 31, 18, 0, tzinfo=timezone.utc)  # 2026-08-01 ICT
    old = now - timedelta(minutes=10)
    recent = now - timedelta(minutes=1)

    _write_file(tmp_path / "barcode_control_test.csv", b"legacy", old)
    _write_file(
        tmp_path / "Digital" / "260801" / "260801_Current_Digital.csv",
        b"",
        old,
    )
    _write_file(
        tmp_path / "Analog" / "260731" / "260731_Current_Analog.csv",
        CURRENT_MES_HEADER,
        recent,
    )
    _write_file(tmp_path / "ANCRMIC" / "260731" / "260731_Current_X.csv", b"invalid", old)
    _write_file(
        tmp_path / "ANCRSensor" / "260731" / "260731_Current_ANCRSensor.csv",
        CURRENT_MES_HEADER,
        old,
    )

    config = AppConfig(
        role="uploader",
        pc_id="current-mes-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="current_mes_daily",
        source_root=tmp_path,
        group_name="Current_Mes",
        machine_id="current-mes-01",
    )

    report = scan_upload_report(config, now=now)

    assert len(report.candidates) == 1
    assert report.current_day == 1
    assert report.unstable == 1
    assert report.invalid_name == 1
    assert report.invalid_content == 0
    assert report.legacy_ignored == 1
    assert scan_upload_candidates(config, now=now) == report.candidates


def test_daily_profile_rolls_to_next_day_at_vietnam_midnight(tmp_path: Path) -> None:
    before_midnight = datetime(2026, 7, 31, 16, 30, tzinfo=timezone.utc)  # 23:30 ICT
    after_midnight = datetime(2026, 7, 31, 17, 0, tzinfo=timezone.utc)  # 00:00 ICT
    _write_file(
        tmp_path / "Digital" / "260731" / "260731_Current_Digital.csv",
        CURRENT_MES_HEADER,
        before_midnight - timedelta(minutes=10),
    )
    config = AppConfig(
        role="uploader",
        pc_id="current-mes-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="current_mes_daily",
        source_root=tmp_path,
        group_name="Current_Mes",
        machine_id="current-mes-01",
    )

    before_report = scan_upload_report(config, now=before_midnight)
    after_report = scan_upload_report(config, now=after_midnight)

    assert before_report.current_day == 1
    assert before_report.candidates == []
    assert [candidate.target_date_yymmdd for candidate in after_report.candidates] == ["260731"]


def test_current_mes_profile_rejects_wrong_header_encoding_and_empty_csv(tmp_path: Path) -> None:
    now = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=10)

    _write_file(
        tmp_path / "Digital" / "260731" / "260731_Current_Digital.csv",
        CURRENT_MES_HEADER,
        old,
    )
    _write_file(
        tmp_path / "Analog" / "260731" / "260731_Current_Analog.csv",
        CURRENT_MES_HEADER.decode("utf-8-sig").encode("utf-8"),
        old,
    )
    _write_file(
        tmp_path / "ANCRMIC" / "260731" / "260731_Current_ANCRMIC.csv",
        "datetime,SN,result\r\n".encode("utf-8-sig"),
        old,
    )
    _write_file(
        tmp_path / "ANCRSensor" / "260731" / "260731_Current_ANCRSensor.csv",
        b"",
        old,
    )
    config = AppConfig(
        role="uploader",
        pc_id="current-mes-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="current_mes_daily",
        source_root=tmp_path,
        group_name="Current_Mes",
        machine_id="current-mes-01",
    )

    report = scan_upload_report(config, now=now)

    assert [candidate.log_type for candidate in report.candidates] == ["Digital"]
    assert report.invalid_content == 3


def test_ranc_profile_rejects_bom_wrong_header_and_invalid_utf8(tmp_path: Path) -> None:
    now = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=10)

    _write_file(tmp_path / "X" / "260731" / "260731_RANC_X.csv", RANC_HEADER, old)
    _write_file(
        tmp_path / "Y" / "260731" / "260731_RANC_Y.csv",
        RANC_HEADER.decode("utf-8").encode("utf-8-sig"),
        old,
    )
    _write_file(
        tmp_path / "Z" / "260731" / "260731_RANC_Z.csv",
        b"\xff\xfeTimestamp,Input_Filename\r\n",
        old,
    )
    config = AppConfig(
        role="uploader",
        pc_id="ranc-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="ranc_daily",
        source_root=tmp_path,
        group_name="ANCR_Sensor",
        machine_id="ranc-01",
    )

    report = scan_upload_report(config, now=now)

    assert [candidate.log_type for candidate in report.candidates] == ["X"]
    assert report.invalid_content == 2


def test_ranc_profile_accepts_sn_header_written_by_current_inspector(tmp_path: Path) -> None:
    # 검사기(RANC_Auto_Inspector, 2026-09 이후)는 Input_Filename 대신 SN 컬럼을 쓴다.
    now = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=10)
    sn_header = RANC_HEADER.replace(b"Input_Filename", b"SN")

    _write_file(tmp_path / "X" / "260731" / "260731_RANC_X.csv", sn_header, old)
    _write_file(tmp_path / "Y" / "260731" / "260731_RANC_Y.csv", RANC_HEADER, old)
    _write_file(
        tmp_path / "Z" / "260731" / "260731_RANC_Z.csv",
        b"Timestamp,SN,dBFS,Vrms,LSB,SENS,g,Judgement\r\n",
        old,
    )
    _write_file(
        tmp_path / "merged" / "260731" / "260731_RANC_XYZ.csv",
        b"\xef\xbb\xbfSN,X_Timestamp\r\n",
        old,
    )
    config = AppConfig(
        role="uploader",
        pc_id="ranc-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_profile="ranc_daily",
        source_root=tmp_path,
        group_name="ANCR_Sensor",
        machine_id="ranc-01",
    )

    report = scan_upload_report(config, now=now)

    assert [candidate.log_type for candidate in report.candidates] == ["X", "Y"]
    # Z(열 부족)와 merged(헤더가 잘린 XYZ)가 형식 오류다.
    assert report.invalid_content == 2
