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


def test_dashboard_shell_uses_local_assets_and_operations_layout(tmp_path: Path) -> None:
    from log_csv_gather.web.app import create_app

    config = _config(tmp_path)
    app = create_app(config, config_path=tmp_path / "config.yaml", port=8765)
    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 200
    html = response.text
    assert "CSV Ops Console" in html
    assert "data-action=\"upload-dry-run\"" in html
    assert "data-action-status=\"upload-dry-run\"" in html
    assert "data-job-progress-bar" in html
    assert "data-job-progress-text" in html
    assert "data-job-counts" in html
    assert "data-feed" in html
    assert "data-log-tail" in html
    assert "System Status" in html
    assert "Scheduler" in html
    assert "data-scheduler-register" in html
    assert "data-scheduler-interval" in html
    assert "value=\"1\"" in html
    assert "시간" in html
    assert "data-role-switch=" not in html
    assert "data-active-reset" in html
    assert html.count("data-active-reset") == 1
    assert "data-state-reset" in html
    assert html.count("data-state-reset") == 1
    assert "support-tools" not in html
    assert "<details" not in html
    assert html.count("data-setup-open") == 1
    assert "data-setup-modal" in html
    assert "data-setup-source-profile" in html
    assert 'value="legacy_summary"' in html
    assert 'value="current_mes_daily"' in html
    assert 'value="ranc_daily"' in html
    assert "data-source-profile" in html
    assert "data-group-name" in html
    assert "data-folder-browser" in html
    assert "Current Job Feed" in html
    assert "Config Summary" in html
    assert "app.log" in html
    assert "https://" not in html
    assert "cdn." not in html
    assert "/static/app.css" in html
    assert "/static/app.js" in html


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


def test_setup_form_renders_and_submits_source_profile_without_replacing_user_fields() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert 'setValue("[data-setup-source-profile]", payload.source_profile || "legacy_summary")' in app_js
    assert 'payload.role === "uploader" ? (payload.source_profile || "legacy_summary") : "-"' in app_js
    assert 'setText("[data-group-name]", payload.group_name || "-")' in app_js
    assert "function getSetupSourceProfile()" in app_js
    assert "payload.source_profile = getSetupSourceProfile();" in app_js
    assert "payload.machine_id = getInputValue" in app_js
    assert "payload.source_root = getInputValue" in app_js


def test_scheduler_interval_is_edited_as_hours_without_refresh_overwrite() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert "function schedulerMinutesToHours" in app_js
    assert "function schedulerHoursToMinutes" in app_js
    assert "function isSchedulerIntervalFocused()" in app_js
    render_scheduler = re.search(
        r"function renderScheduler\(payload\) \{(?P<body>.*?)\n\}",
        app_js,
        re.DOTALL,
    )
    assert render_scheduler is not None
    assert "!isSchedulerIntervalFocused()" in render_scheduler.group("body")
    assert "interval_minutes: schedulerHoursToMinutes(intervalHours)" in app_js


def test_scheduler_interval_edit_is_not_reset_after_input_blur() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert "schedulerIntervalDirty: false" in app_js
    assert "function isSchedulerIntervalDirty()" in app_js
    assert 'state.schedulerIntervalDirty = true;' in app_js
    assert 'state.schedulerIntervalDirty = false;' in app_js
    render_scheduler = re.search(
        r"function renderScheduler\(payload\) \{(?P<body>.*?)\n\}",
        app_js,
        re.DOTALL,
    )
    assert render_scheduler is not None
    assert "!isSchedulerIntervalDirty()" in render_scheduler.group("body")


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


def test_action_buttons_follow_server_job_lifecycle_without_waiting_for_full_refresh() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    start_action = app_js[app_js.index("async function startAction(action)") : app_js.index("async function refreshJob()")]
    refresh_job = app_js[app_js.index("async function refreshJob()") : app_js.index("async function refreshFeed()")]

    assert "actionRequestInFlight: false" in app_js
    assert "await refreshJob();" not in start_action
    assert "await refreshAll();" not in start_action
    assert 'fetchJson("/api/jobs/active")' in refresh_job
    assert "if (state.activeJobId) return;" in refresh_job
    assert "setButtonsDisabled(state.actionRequestInFlight || !finished)" in refresh_job
    assert 'job.result?.ok === true' in refresh_job
    assert 'doctorVerificationRequired: document.body.dataset.setupRequired === "true"' in app_js
    assert "payload.doctor_verification_required ?? payload.setup_required" in app_js


def test_local_state_reset_button_calls_reset_api() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert "async function resetLocalState()" in app_js
    assert 'fetchJson("/api/state/reset", { method: "POST" })' in app_js
    assert 'document.querySelector("[data-state-reset]")' in app_js


def test_settings_reset_message_reports_scheduler_unregister() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")

    assert "async function resetActiveConfig()" in app_js
    assert "payload.scheduler_unregistered" in app_js
    assert "기존 스케줄러는 등록해제되었습니다." in app_js
