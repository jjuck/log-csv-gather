from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from log_csv_gather.config import AppConfig, ConfigError, SchedulerConfig, load_config
from log_csv_gather.scheduler import ScheduledTaskStatus
from log_csv_gather.web.app import create_app


class FakeSchedulerService:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.registered = False
        self.enabled = config.scheduler.enabled
        self.status_calls = 0
        self.status_delay_seconds = 0.0
        self.status_thread_ids: list[int] = []
        self.status_error: str | None = None
        self.status_started = threading.Event()
        self.status_release: threading.Event | None = None
        self.status_active_calls = 0
        self.status_max_concurrent_calls = 0
        self.status_guard = threading.Lock()

    def status(self) -> ScheduledTaskStatus:
        with self.status_guard:
            self.status_calls += 1
            self.status_active_calls += 1
            self.status_max_concurrent_calls = max(self.status_max_concurrent_calls, self.status_active_calls)
        self.status_thread_ids.append(threading.get_ident())
        self.status_started.set()
        try:
            if self.status_delay_seconds:
                time.sleep(self.status_delay_seconds)
            if self.status_release is not None:
                self.status_release.wait(timeout=2)
            return ScheduledTaskStatus(
                supported=True,
                task_name=self.config.scheduler.task_name or f"LogCsvGather-{self.config.pc_id}-{self.config.role}",
                configured_enabled=self.config.scheduler.enabled,
                configured_interval_minutes=self.config.scheduler.interval_minutes,
                registered=self.registered,
                enabled=self.enabled if self.registered else None,
                interval_minutes=self.config.scheduler.interval_minutes if self.registered else None,
                state="Ready" if self.registered and self.enabled else "Disabled" if self.registered else None,
                command="run.bat upload-once config.yaml" if self.registered else None,
                error=self.status_error,
            )
        finally:
            with self.status_guard:
                self.status_active_calls -= 1

    def register_or_update(self, interval_minutes: int | None = None, enabled: bool | None = None) -> ScheduledTaskStatus:
        self.registered = True
        if enabled is not None:
            self.enabled = enabled
        return self.status()

    def unregister(self) -> ScheduledTaskStatus:
        self.registered = False
        self.enabled = False
        return self.status()

    def set_enabled(self, enabled: bool) -> ScheduledTaskStatus:
        self.registered = True
        self.enabled = enabled
        return self.status()


def _write_config(tmp_path: Path, interval: int = 60, enabled: bool = True) -> Path:
    source_root = tmp_path / "source"
    source_root.mkdir()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
role: uploader
pc_id: field-pc-01
drive_root_folder_id: drive-root-id
source_root: "{source_root.as_posix()}"
state_dir: "{(tmp_path / "state").as_posix()}"
group_name: Array_MIC
machine_id: 성능검사기_1
scheduler:
  enabled: {str(enabled).lower()}
  interval_minutes: {interval}
  task_name:
""",
        encoding="utf-8",
    )
    return config_path


def _write_role_configs(tmp_path: Path) -> Path:
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir()
    source_root = tmp_path / "source"
    source_root.mkdir()
    (configs_dir / "production.uploader.yaml").write_text(
        f"""
role: uploader
pc_id: field-pc-01
drive_root_folder_id: drive-root-id
source_root: "{source_root.as_posix()}"
state_dir: "../runtime/uploader"
group_name: Array_MIC
machine_id: machine-1
""",
        encoding="utf-8",
    )
    (configs_dir / "production.downloader.yaml").write_text(
        """
role: downloader
pc_id: management-pc-01
drive_root_folder_id: drive-root-id
download_root: "../runtime/downloads"
state_dir: "../runtime/downloader"
""",
        encoding="utf-8",
    )
    active_path = configs_dir / "active.yaml"
    active_path.write_text((configs_dir / "production.uploader.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return active_path


def test_scheduler_status_api_returns_configured_task_context(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=45)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    response = client.get("/api/scheduler")

    assert response.status_code == 200
    payload = response.json()
    assert payload["supported"] is True
    assert payload["registered"] is False
    assert payload["configured_interval_minutes"] == 45
    assert payload["task_name"] == "LogCsvGather-field-pc-01-uploader"


def test_scheduler_status_api_coalesces_concurrent_reads_and_offloads_work(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=45)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    fake.status_delay_seconds = 0.05
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )

    async def request_statuses() -> tuple[list[httpx.Response], int]:
        event_loop_thread_id = threading.get_ident()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            responses = await asyncio.gather(*(client.get("/api/scheduler") for _ in range(4)))
        return responses, event_loop_thread_id

    responses, event_loop_thread_id = asyncio.run(request_statuses())

    assert all(response.status_code == 200 for response in responses)
    assert fake.status_calls == 1
    assert len(fake.status_thread_ids) == 1
    assert fake.status_thread_ids[0] != event_loop_thread_id


def test_cancelled_scheduler_request_keeps_lock_until_worker_finishes(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=45)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    fake.status_release = threading.Event()
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )

    async def cancel_then_retry() -> tuple[BaseException, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first = asyncio.create_task(client.get("/api/scheduler"))
            assert await asyncio.to_thread(fake.status_started.wait, 1)
            first.cancel()
            second = asyncio.create_task(client.get("/api/scheduler"))
            await asyncio.sleep(0.05)
            assert fake.status_calls == 1
            assert fake.status_max_concurrent_calls == 1
            fake.status_release.set()
            first_result = (await asyncio.gather(first, return_exceptions=True))[0]
            second_response = await second
        assert isinstance(first_result, BaseException)
        return first_result, second_response

    first_result, second_response = asyncio.run(cancel_then_retry())

    assert isinstance(first_result, asyncio.CancelledError)
    assert second_response.status_code == 200
    assert fake.status_calls == 2
    assert fake.status_max_concurrent_calls == 1


def test_scheduler_status_api_reuses_cache_until_it_expires(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=45)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    first = client.get("/api/scheduler")
    second = client.get("/api/scheduler")
    app.state.scheduler_status_cache_expires_at = 0.0
    refreshed = client.get("/api/scheduler")

    assert first.status_code == second.status_code == refreshed.status_code == 200
    assert fake.status_calls == 2


def test_scheduler_status_api_does_not_cache_error_status(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=45)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    fake.status_error = "temporary PowerShell failure"
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    failed = client.get("/api/scheduler")
    fake.status_error = None
    recovered = client.get("/api/scheduler")

    assert failed.status_code == recovered.status_code == 200
    assert failed.json()["error"] == "temporary PowerShell failure"
    assert recovered.json()["error"] is None
    assert fake.status_calls == 2


def test_scheduler_register_updates_config_and_task(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, interval=60, enabled=True)
    config = load_config(config_path)
    services: list[FakeSchedulerService] = []

    def factory(current_config: AppConfig) -> FakeSchedulerService:
        service = FakeSchedulerService(current_config)
        services.append(service)
        return service

    app = create_app(config, config_path=config_path, port=8765, scheduler_service_factory=factory)
    client = TestClient(app)

    response = client.post("/api/scheduler/register", json={"interval_minutes": 30, "enabled": False})

    assert response.status_code == 200
    payload = response.json()
    assert payload["registered"] is True
    assert payload["configured_interval_minutes"] == 30
    assert payload["configured_enabled"] is False
    assert load_config(config_path).scheduler == SchedulerConfig(enabled=False, interval_minutes=30, task_name=None)
    assert app.state.config.scheduler.interval_minutes == 30
    assert services[-1].config.scheduler.enabled is False


def test_scheduler_enable_disable_and_unregister_apis(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    config = load_config(config_path)
    fake = FakeSchedulerService(replace(config, scheduler=SchedulerConfig(enabled=True, interval_minutes=60)))
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    disabled = client.post("/api/scheduler/disable")
    enabled = client.post("/api/scheduler/enable")
    removed = client.post("/api/scheduler/unregister")

    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert enabled.json()["enabled"] is True
    assert removed.json()["registered"] is False
    status_calls_after_mutations = fake.status_calls
    cached = client.get("/api/scheduler")
    assert cached.status_code == 200
    assert fake.status_calls == status_calls_after_mutations


def test_scheduler_unregister_config_failure_does_not_leave_stale_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = _write_config(tmp_path)
    config = load_config(config_path)
    fake = FakeSchedulerService(config)
    fake.registered = True
    app = create_app(
        config,
        config_path=config_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    initial = client.get("/api/scheduler")

    def fail_update(*args, **kwargs):
        raise ConfigError("config write failed")

    monkeypatch.setattr("log_csv_gather.web.app.update_scheduler_settings", fail_update)
    failed = client.post("/api/scheduler/unregister")
    refreshed = client.get("/api/scheduler")

    assert initial.status_code == 200
    assert initial.json()["registered"] is True
    assert failed.status_code == 400
    assert refreshed.status_code == 200
    assert refreshed.json()["registered"] is False
    assert fake.status_calls == 3


def test_active_config_api_switches_role_and_unregistered_existing_task(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    config = load_config(active_path)
    fake = FakeSchedulerService(config)
    fake.registered = True
    app = create_app(
        config,
        config_path=active_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)
    initial_status = client.get("/api/scheduler")

    response = client.post("/api/config/role", json={"role": "downloader"})

    assert initial_status.status_code == 200
    assert response.status_code == 200
    payload = response.json()
    assert payload["role"] == "downloader"
    assert payload["active_exists"] is True
    assert payload["scheduler_unregistered"] is True
    assert fake.registered is False
    assert app.state.config.role == "downloader"
    assert app.state.config_path == active_path
    assert load_config(active_path).role == "downloader"
    calls_after_role_switch = fake.status_calls
    refreshed = client.get("/api/scheduler")
    assert refreshed.status_code == 200
    assert fake.status_calls == calls_after_role_switch + 1


def test_active_config_reset_api_deletes_active_yaml(tmp_path: Path) -> None:
    active_path = _write_role_configs(tmp_path)
    config = load_config(active_path)
    fake = FakeSchedulerService(config)
    fake.registered = True
    app = create_app(
        config,
        config_path=active_path,
        port=8765,
        scheduler_service_factory=lambda _: fake,
    )
    client = TestClient(app)

    response = client.post("/api/config/active/reset")

    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert response.json()["scheduler_unregistered"] is True
    assert response.json()["restart_recommended"] is True
    assert fake.registered is False
    assert not active_path.exists()
