from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig
from log_csv_gather.web.app import create_app
from log_csv_gather.web.folder_picker import FolderPickerBusy, FolderPickerUnavailable


def _client(tmp_path: Path, picker) -> TestClient:
    config = AppConfig(role="uploader", pc_id="m1", drive_root_folder_id="r", state_dir=tmp_path / "s",
                       source_root=tmp_path, group_name="Array_MIC", machine_id="m1")
    return TestClient(create_app(config, config_path=tmp_path / "c.yaml", port=1, folder_picker=picker))


def test_pick_folder_returns_selected_path_with_target_title(tmp_path: Path) -> None:
    calls = []
    client = _client(tmp_path, lambda title, initial: calls.append((title, initial)) or "D:\\로그")
    payload = client.post("/api/local/pick-folder", json={"target": "download_root", "initial": "C:\\x"}).json()
    assert payload == {"supported": True, "path": "D:\\로그", "cancelled": False}
    assert calls == [("받은 로그를 저장할 폴더 선택", "C:\\x")]


def test_pick_folder_reports_cancel_unavailable_and_busy(tmp_path: Path) -> None:
    assert _client(tmp_path, lambda t, i: None).post("/api/local/pick-folder", json={}).json()["cancelled"] is True

    def unavailable(t, i):
        raise FolderPickerUnavailable("no windows")

    payload = _client(tmp_path, unavailable).post("/api/local/pick-folder", json={}).json()
    assert payload["supported"] is False and payload["message"] == "no windows"

    def busy(t, i):
        raise FolderPickerBusy("already open")

    assert _client(tmp_path, busy).post("/api/local/pick-folder", json={}).status_code == 409


def test_setup_browse_buttons_use_native_picker_with_web_fallback() -> None:
    app_js = Path("src/log_csv_gather/web/static/app.js").read_text(encoding="utf-8")
    assert 'fetchJson("/api/local/pick-folder"' in app_js
    assert "pickFolder(button.dataset.folderOpen, button)" in app_js
    picker = app_js[app_js.index("async function pickFolder(") : app_js.index("async function openFolderBrowser(")]
    assert "openFolderBrowser(targetName)" in picker  # 창을 띄울 수 없으면 웹 탐색기로 대신한다.
