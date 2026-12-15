from __future__ import annotations

import threading
from pathlib import Path

from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig, load_config
from log_csv_gather.scheduler import ScheduledTaskStatus
from log_csv_gather.web.app import create_app


class FakeSchedulerService:
    def __init__(self, config: AppConfig, registered: bool = False) -> None:
        self.config = config
        self.registered = registered
        self.unregister_called = False

    def status(self) -> ScheduledTaskStatus:
        return ScheduledTaskStatus(
            supported=True,
            task_name=f"LogCsvGather-{self.config.pc_id}-{self.config.role}",
            configured_enabled=self.config.scheduler.enabled,
            configured_interval_minutes=self.config.scheduler.interval_minutes,
            registered=self.registered,
            enabled=True if self.registered else None,
            interval_minutes=self.config.scheduler.interval_minutes if self.registered else None,
            state="Ready" if self.registered else None,
            command="run.bat upload-once configs\\active.yaml" if self.registered else None,
        )

    def unregister(self) -> ScheduledTaskStatus:
        self.unregister_called = True
        self.registered = False
        return self.status()


def _write_role_configs(tmp_path: Path) -> Path:
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir()
    source_root = tmp_path / "source"
    source_root.mkdir()
    (configs_dir / "production.uploader.yaml").write_text(
        f"""
role: uploader
pc_id: field-pc-01
drive_root_folder_id: replace-with-google-drive-folder-id
source_root: "{source_root.as_posix()}"
state_dir: "../runtime/uploader"
group_name: Array_MIC
machine_id: machine-1
credentials_file: "../secrets/oauth-client.json"
token_file: "../runtime/uploader/token.json"
""",
        encoding="utf-8",
    )
    (configs_dir / "production.downloader.yaml").write_text(
        """
role: downloader
pc_id: management-pc-01
drive_root_folder_id: replace-with-google-drive-folder-id
download_root: "../runtime/downloads"
state_dir: "../runtime/downloader"
credentials_file: "../secrets/oauth-client.json"
token_file: "../runtime/downloader/token.json"
""",
        encoding="utf-8",
    )
    active_path = configs_dir / "active.yaml"
    active_path.write_text((configs_dir / "production.uploader.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return active_path


def test_setup_api_saves_active_config_and_unregisters_existing_scheduler(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    selected_root = tmp_path / "field-root"
    selected_root.mkdir()
    (selected_root / "PAS Test data").mkdir()
    (selected_root / "LITE Test data").mkdir()
    config = load_config(active_path)
    fake_scheduler = FakeSchedulerService(config, registered=True)
    app = create_app(
        config,
        config_path=active_path,
        port=8765,
        scheduler_service_factory=lambda _: fake_scheduler,
    )
    client = TestClient(app)

    response = client.post(
        "/api/config/setup",
        json={
            "role": "uploader",
            "pc_id": "현장 PC 01",
            "drive_root_folder_id": "drive-root-real",
            "source_profile": "legacy_summary",
            "machine_id": "성능검사기 1",
            "source_root": str(selected_root),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["role"] == "uploader"
    assert payload["pc_id"] == "현장_PC_01"
    assert payload["machine_id"] == "성능검사기_1"
    assert payload["source_profile"] == "legacy_summary"
    assert payload["scheduler_unregistered"] is True
    assert payload["doctor_verification_required"] is True
    assert payload["path_validation"]["status"] == "warning"
    assert payload["path_validation"]["found_count"] == 2
    assert fake_scheduler.unregister_called is True
    assert app.state.config.pc_id == "현장_PC_01"
    assert client.get("/api/config/active").json()["doctor_verification_required"] is True
    reloaded = load_config(active_path)
    assert reloaded.drive_root_folder_id == "drive-root-real"
    assert reloaded.source_root == selected_root
    assert reloaded.source_profile == "legacy_summary"
    assert reloaded.credentials_file == (active_path.parent / ".." / "secrets" / "oauth-client.json").resolve(strict=False)


def test_setup_api_saves_current_mes_profile_and_uses_profile_path_validation(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    selected_root = tmp_path / "current-mes-logs"
    selected_root.mkdir()
    config = load_config(active_path)
    fake_scheduler = FakeSchedulerService(config)
    app = create_app(
        config,
        config_path=active_path,
        port=8765,
        scheduler_service_factory=lambda _: fake_scheduler,
    )
    client = TestClient(app)

    response = client.post(
        "/api/config/setup",
        json={
            "role": "uploader",
            "pc_id": "current-mes-01",
            "drive_root_folder_id": "drive-root-real",
            "source_profile": "current_mes_daily",
            "machine_id": "Current MES 장비",
            "source_root": str(selected_root),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_profile"] == "current_mes_daily"
    assert payload["group_name"] == "Current_Mes"
    assert payload["machine_id"] == "Current_MES_장비"
    assert payload["source_root"] == str(selected_root)
    assert payload["path_validation"]["status"] == "warning"
    assert payload["path_validation"]["source_profile"] == "current_mes_daily"
    assert payload["path_validation"]["found"] == []
    assert payload["path_validation"]["missing"] == [
        "Digital",
        "Analog",
        "ANCRMIC",
        "ANCRSensor",
    ]
    reloaded = load_config(active_path)
    assert reloaded.source_profile == "current_mes_daily"
    assert reloaded.group_name == "Current_Mes"


def test_setup_api_saves_ranc_profile_to_ancr_sensor_drive_group(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    selected_root = tmp_path / "ranc-output-results"
    selected_root.mkdir()
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post(
        "/api/config/setup",
        json={
            "role": "uploader",
            "pc_id": "ranc-01",
            "drive_root_folder_id": "drive-root-real",
            "source_profile": "ranc_daily",
            "machine_id": "ranc-inspector-01",
            "source_root": str(selected_root),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_profile"] == "ranc_daily"
    assert payload["group_name"] == "ANCR_Sensor"
    assert load_config(active_path).group_name == "ANCR_Sensor"


def test_active_job_blocks_config_state_and_scheduler_mutations(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    config = load_config(active_path)
    fake_scheduler = FakeSchedulerService(config)
    started = threading.Event()
    release = threading.Event()

    def slow_runner(action, progress):
        started.set()
        release.wait(timeout=10)
        return {"processed_count": 0, "success_count": 0}

    app = create_app(
        config,
        config_path=active_path,
        port=8765,
        action_runner=slow_runner,
        scheduler_service_factory=lambda _: fake_scheduler,
    )
    client = TestClient(app)

    action_response = client.post("/api/actions/upload-dry-run")
    assert action_response.status_code == 202
    assert started.wait(timeout=2)

    try:
        responses = [
            client.post(
                "/api/config/setup",
                json={
                    "role": "uploader",
                    "pc_id": "field-pc-02",
                    "drive_root_folder_id": "drive-root-new",
                    "machine_id": "machine-2",
                    "source_root": str(tmp_path / "source"),
                },
            ),
            client.post("/api/config/role", json={"role": "downloader"}),
            client.post("/api/config/active/reset"),
            client.post("/api/state/reset"),
            client.post("/api/scheduler/register", json={"interval_minutes": 60, "enabled": True}),
            client.post("/api/scheduler/enable"),
            client.post("/api/scheduler/disable"),
            client.post("/api/scheduler/unregister"),
        ]
    finally:
        release.set()
        app.state.job_manager.wait(action_response.json()["job_id"], timeout=2)

    assert all(response.status_code == 409 for response in responses)
    assert all(response.json()["detail"]["existing_action"] == "upload-dry-run" for response in responses)
    assert app.state.config.pc_id == "field-pc-01"
    assert fake_scheduler.unregister_called is False


def test_validate_path_api_reports_uploader_folder_coverage(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    root = tmp_path / "partial-root"
    root.mkdir()
    (root / "PAS Test data").mkdir()
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post("/api/local/validate-path", json={"role": "uploader", "path": str(root)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "warning"
    assert payload["found_count"] == 1
    assert "PAS Test data" in payload["found"]
    assert "LITE Test data" in payload["missing"]
    assert "SMIC_Test data" in payload["missing"]


def test_validate_path_api_warns_for_empty_ranc_output_root(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    root = tmp_path / "output_results"
    root.mkdir()
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post(
        "/api/local/validate-path",
        json={
            "role": "uploader",
            "path": str(root),
            "source_profile": "ranc_daily",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "warning"
    assert payload["source_profile"] == "ranc_daily"
    assert payload["found"] == []
    assert payload["missing"] == ["X", "Y", "Z", "merged"]
    assert payload["found_count"] == 0


def test_validate_path_api_reports_current_mes_folder_coverage(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    root = tmp_path / "current-logs"
    root.mkdir()
    (root / "Digital").mkdir()
    (root / "ANCRMIC").mkdir()
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post(
        "/api/local/validate-path",
        json={
            "role": "uploader",
            "path": str(root),
            "source_profile": "current_mes_daily",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "warning"
    assert payload["found"] == ["Digital", "ANCRMIC"]
    assert payload["missing"] == ["Analog", "ANCRSensor"]
    assert payload["found_count"] == 2


def test_validate_path_api_rejects_unknown_source_profile(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    root = tmp_path / "logs"
    root.mkdir()
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post(
        "/api/local/validate-path",
        json={
            "role": "uploader",
            "path": str(root),
            "source_profile": "unknown",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert response.json()["message"] == "unknown source profile"


def test_folder_browser_lists_folders_without_files(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    (tmp_path / "visible-folder").mkdir()
    (tmp_path / "plain-file.txt").write_text("hidden from folder browser", encoding="utf-8")
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.get("/api/local/folders", params={"path": str(tmp_path)})

    assert response.status_code == 200
    payload = response.json()
    names = {item["name"] for item in payload["folders"]}
    assert "visible-folder" in names
    assert "plain-file.txt" not in names


def test_setup_api_rejects_path_unsafe_names(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    app = create_app(load_config(active_path), config_path=active_path, port=8765)
    client = TestClient(app)

    response = client.post(
        "/api/config/setup",
        json={
            "role": "uploader",
            "pc_id": "bad/name",
            "drive_root_folder_id": "drive-root-real",
            "machine_id": "machine-1",
            "source_root": str(tmp_path / "source"),
        },
    )

    assert response.status_code == 400
    assert "unsafe" in response.json()["detail"]


def test_uploader_setup_without_pc_name_uses_machine_name(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    selected_root = tmp_path / "field-root"
    (selected_root / "HM-3903-011 Test data").mkdir(parents=True)
    config = load_config(active_path)
    app = create_app(config, config_path=active_path, port=8765, scheduler_service_factory=lambda _: FakeSchedulerService(config))
    client = TestClient(app)

    response = client.post(
        "/api/config/setup",
        json={
            "role": "uploader",
            "drive_root_folder_id": "drive-root-real",
            "source_profile": "legacy_summary",
            "machine_id": "HY MIC Machine 1",
            "source_root": str(selected_root),
        },
    )

    assert response.status_code == 200
    reloaded = load_config(active_path)
    # PC 이름은 검사기 이름과 같아지고, Drive 경로를 정하는 검사기 이름은 입력값 그대로다.
    assert reloaded.machine_id == "HY_MIC_Machine_1"
    assert reloaded.pc_id == "HY_MIC_Machine_1"


def test_dashboard_setup_asks_uploader_for_machine_name_only() -> None:
    html = Path("src/log_csv_gather/web/templates/index.html").read_text(encoding="utf-8")
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    downloader_panel = html[html.index('data-setup-role-panel="downloader"') :]
    uploader_panel = html[html.index('data-setup-role-panel="uploader"') : html.index('data-setup-role-panel="downloader"')]
    assert "data-setup-pc-id" in downloader_panel
    assert "data-setup-pc-id" not in uploader_panel
    assert "data-setup-machine-id" in uploader_panel
    assert "payload.pc_id = payload.machine_id;" in app_js
