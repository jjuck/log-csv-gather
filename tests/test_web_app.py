from __future__ import annotations

from pathlib import Path
import re

from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig
def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        role="uploader",
        pc_id="field-pc-01",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        source_root=tmp_path / "source",
        group_name="Array_MIC",
        machine_id="machine-1",
        source_profile="legacy_summary",
    )


def test_health_endpoint_reports_local_runtime_context(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    config = _config(tmp_path)
    app = create_app(config, config_path=tmp_path / "config.yaml", port=8765)
    client = TestClient(app)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "ok": True,
        "app": "log-csv-gather",
        "role": "uploader",
        "pc_id": "field-pc-01",
        "host": "127.0.0.1",
        "port": 8765,
        "url": "http://127.0.0.1:8765",
        "config_path": str(tmp_path / "config.yaml"),
        "state_dir": str(tmp_path / "state"),
    }



def test_static_assets_are_served_with_no_store_cache_policy(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    config = _config(tmp_path)
    app = create_app(config, config_path=tmp_path / "config.yaml", port=8765)
    client = TestClient(app)

    response = client.get("/static/app.css")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "--surface:" in response.text


def test_setup_form_is_not_refilled_while_modal_is_open() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert "function isSetupModalOpen()" in app_js
    render_active_config = re.search(
        r"function renderActiveConfig\(payload\) \{(?P<body>.*?)\n\}",
        app_js,
        re.DOTALL,
    )
    assert render_active_config is not None
    assert "if (!isSetupModalOpen())" in render_active_config.group("body")





def test_fast_polling_excludes_scheduler_and_prevents_overlapping_refreshes() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    operational = app_js[
        app_js.index("async function refreshOperational()") : app_js.index("async function refreshConfiguration()")
    ]
    configuration = app_js[
        app_js.index("async function refreshConfiguration()") : app_js.index("async function refreshAll()")
    ]

    assert "operationalRefreshInFlight: false" in app_js
    assert "configurationRefreshInFlight: false" in app_js
    assert "configurationPollingMs: 30000" in app_js
    assert "if (state.operationalRefreshInFlight) return;" in operational
    assert "refreshScheduler()" not in operational
    assert "refreshScheduler()" in configuration
    assert "settleRefreshes([" in operational
    assert "settleRefreshes([" in configuration
    assert "Promise.allSettled(promises)" in app_js
    assert "setInterval(refreshOperational, state.pollingMs)" in app_js
    assert "setInterval(refreshConfiguration, state.configurationPollingMs)" in app_js
    assert "setInterval(refreshAll, state.pollingMs)" not in app_js


def test_dashboard_shell_uses_local_assets_and_role_specific_actions(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    config = _config(tmp_path)
    client = TestClient(create_app(config, config_path=tmp_path / "config.yaml", port=8765))

    html = client.get("/").text

    # 공장 PC는 인터넷이 없을 수 있어 외부 CSS/스크립트를 쓰지 않는다.
    assert "https://" not in html
    assert "cdn." not in html
    assert "/static/app.css" in html and "/static/app.js" in html
    assert "로그 수집기" in html
    # 업로드 PC에는 업로드 작업만 보인다.
    assert 'data-action="upload-once"' in html
    assert "data-field-status" not in html
    assert 'data-action="upload-dry-run"' in html
    assert 'data-action="download-once"' not in html
    for marker in [
        "data-hero",
        "data-job-progress-bar",
        "data-auto-toggle",
        "data-scheduler-interval",
        "data-collection",
        "data-history",
        "data-feed",
        "data-log-tail",
        "data-setup-modal",
        "data-setup-source-profile",
        "data-folder-browser",
    ]:
        assert marker in html, marker
    assert html.count("data-active-reset") == 1
    assert html.count("data-state-reset") == 1
    assert 'value="legacy_summary"' in html and 'value="ranc_daily"' in html
    assert 'value="1" selected' in html


def test_dashboard_for_downloader_shows_download_action_only(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    config = AppConfig(
        role="downloader",
        pc_id="office-pc",
        drive_root_folder_id="drive-root-id",
        state_dir=tmp_path / "state",
        download_root=tmp_path / "downloads",
    )
    html = TestClient(create_app(config, config_path=tmp_path / "config.yaml", port=8765)).get("/").text

    assert 'data-action="download-once"' in html
    assert 'data-action="upload-once"' not in html
    assert "관리 PC · 다운로드" in html
    # 관리 PC에만 현장 PC 상태 표가 있다.
    assert "data-field-status" in html


def test_dashboard_script_keeps_safety_guards() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    # 스케줄러 간격은 시간 단위로 편집하고, 편집 중에는 주기 새로고침이 덮어쓰지 않는다.
    assert "function schedulerMinutesToHours" in app_js
    assert "interval_minutes: schedulerHoursToMinutes(intervalHours)" in app_js
    render_scheduler = app_js[app_js.index("function renderScheduler()") : app_js.index("function formatYymmdd(")]
    assert "!isSchedulerIntervalFocused()" in render_scheduler
    assert "!isSchedulerIntervalDirty()" in render_scheduler
    # 초기설정 창이 열려 있는 동안 서버 값으로 입력란을 다시 채우지 않는다.
    render_active = app_js[app_js.index("function renderActiveConfig(payload)") : app_js.index("async function resetActiveConfig()")]
    assert "if (!isSetupModalOpen()) fillSetupForm(payload);" in render_active
    # 설정 저장 요청에 업로더 필드가 실린다.
    assert "payload.source_profile = getSetupSourceProfile();" in app_js
    assert "payload.machine_id = getInputValue" in app_js
    assert "payload.source_root = getInputValue" in app_js
    # 실행 버튼은 서버 작업 상태를 따르고, 설정 변경 뒤 점검 전 실행은 확인을 받는다.
    refresh_job = app_js[app_js.index("async function refreshJob()") : app_js.index("function announceFinishedJob(")]
    assert 'fetchJson("/api/jobs/active")' in refresh_job
    assert "setButtonsDisabled(state.actionRequestInFlight || !finished)" in refresh_job
    assert "state.doctorVerificationRequired" in app_js
    assert "payload.doctor_verification_required ?? payload.setup_required" in app_js
    # 초기화 버튼은 확인 후에만 API를 부른다.
    for api in ['"/api/state/reset"', '"/api/config/active/reset"', '"/api/scheduler/unregister"']:
        assert api in app_js
    assert app_js.count("window.confirm(") >= 5

