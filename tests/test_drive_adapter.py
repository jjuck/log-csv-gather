from __future__ import annotations

import copy
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from typing import Any

import pytest

from log_csv_gather.drive import DriveDuplicateError, GoogleDriveAdapter


class FakeRequest:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.execute_kwargs: list[dict] = []

    def execute(self, **kwargs):
        self.execute_kwargs.append(kwargs)
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


class FakeFilesResource:
    def __init__(
        self,
        root_metadata: dict | None = None,
        *,
        list_responses: list[dict] | None = None,
        create_responses: list[dict] | None = None,
        update_responses: list[dict] | None = None,
    ) -> None:
        self.last_list_request: FakeRequest | None = None
        self.last_get_request: FakeRequest | None = None
        self.last_get_kwargs: dict | None = None
        self.list_responses = deque(list_responses or [])
        self.create_responses = deque(create_responses or [])
        self.update_responses = deque(update_responses or [])
        self.list_calls: list[dict] = []
        self.create_calls: list[dict] = []
        self.update_calls: list[dict] = []
        self.create_requests: list[FakeRequest] = []
        self.update_requests: list[FakeRequest] = []
        self.call_order: list[str] = []
        self.get_call_count = 0
        self.root_metadata = root_metadata or {
            "id": "root-folder-id",
            "mimeType": GoogleDriveAdapter.FOLDER_MIME_TYPE,
            "trashed": False,
        }

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        self.call_order.append("list")
        response = self.list_responses.popleft() if self.list_responses else {"files": []}
        self.last_list_request = FakeRequest(response)
        return self.last_list_request

    def get(self, **kwargs):
        self.get_call_count += 1
        self.last_get_kwargs = kwargs
        self.last_get_request = FakeRequest(self.root_metadata)
        return self.last_get_request

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        self.call_order.append("create")
        response = self.create_responses.popleft()
        request = FakeRequest(response)
        self.create_requests.append(request)
        return request

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        self.call_order.append("update")
        response = self.update_responses.popleft()
        request = FakeRequest(response)
        self.update_requests.append(request)
        return request


class FakeService:
    def __init__(self, root_metadata: dict | None = None, **resource_kwargs) -> None:
        self.files_resource = FakeFilesResource(root_metadata, **resource_kwargs)

    def files(self):
        return self.files_resource


class CallbackRequest:
    def __init__(self, callback) -> None:
        self.callback = callback

    def execute(self, **kwargs):
        return self.callback()


class ConcurrentFilesResource:
    def __init__(self, post_visibility: str = "all") -> None:
        self._lock = threading.RLock()
        self._initial_list_barrier = threading.Barrier(2)
        self._create_barrier = threading.Barrier(2)
        self._post_list_barrier = threading.Barrier(2)
        self._post_visibility = post_visibility
        self._list_count = 0
        self._create_count = 0
        self._files: dict[str, dict[str, Any]] = {}
        self._created_by_thread: dict[int, str] = {}

    def list(self, **kwargs):
        with self._lock:
            self._list_count += 1
            ordinal = self._list_count

        def execute():
            if ordinal <= 2:
                self._initial_list_barrier.wait(timeout=5)
                return {"files": []}
            with self._lock:
                own_id = self._created_by_thread.get(threading.get_ident())
                snapshot = [
                    copy.deepcopy(item)
                    for item in self._files.values()
                    if not item.get("trashed")
                    and (
                        self._post_visibility != "other_only"
                        or item["id"] != own_id
                    )
                ]
            self._post_list_barrier.wait(timeout=5)
            return {"files": snapshot}

        return CallbackRequest(execute)

    def create(self, **kwargs):
        def execute():
            with self._lock:
                self._create_count += 1
                ordinal = self._create_count
                file_id = f"created-{ordinal}"
                item = {
                    "id": file_id,
                    "name": kwargs["body"]["name"],
                    "mimeType": "application/json",
                    "createdTime": f"2026-07-31T01:00:00.00{ordinal}Z",
                    "modifiedTime": f"2026-07-31T01:00:00.00{ordinal}Z",
                    "size": "10",
                    "md5Checksum": file_id,
                    "appProperties": copy.deepcopy(
                        kwargs["body"].get("appProperties", {})
                    ),
                    "trashed": False,
                }
                self._files[file_id] = item
                self._created_by_thread[threading.get_ident()] = file_id
                response = copy.deepcopy(item)
            self._create_barrier.wait(timeout=5)
            return response

        return CallbackRequest(execute)

    def update(self, **kwargs):
        def execute():
            with self._lock:
                item = self._files[kwargs["fileId"]]
                body = kwargs["body"]
                if "name" in body:
                    item["name"] = body["name"]
                if "appProperties" in body:
                    item["appProperties"] = copy.deepcopy(body["appProperties"])
                if body.get("trashed") is True:
                    item["trashed"] = True
                return copy.deepcopy(item)

        return CallbackRequest(execute)

    def live_files(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                copy.deepcopy(item)
                for item in self._files.values()
                if not item.get("trashed")
            ]


class ConcurrentService:
    def __init__(self, post_visibility: str = "all") -> None:
        self.files_resource = ConcurrentFilesResource(post_visibility=post_visibility)

    def files(self):
        return self.files_resource


def drive_file(
    file_id: str,
    *,
    modified: str,
    created: str,
    name: str = "status.json",
    managed_path: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": file_id,
        "name": name,
        "mimeType": "application/json",
        "createdTime": created,
        "modifiedTime": modified,
        "size": "10",
        "md5Checksum": file_id,
    }
    if managed_path is not None:
        item["appProperties"] = {
            GoogleDriveAdapter.LOGICAL_PATH_PROPERTY: managed_path,
        }
    return item


def drive_folder(folder_id: str, *, created: str, name: str) -> dict[str, str]:
    return {
        "id": folder_id,
        "name": name,
        "mimeType": GoogleDriveAdapter.FOLDER_MIME_TYPE,
        "createdTime": created,
        "modifiedTime": created,
    }


def test_find_file_executes_drive_request_with_configured_retries() -> None:
    service = FakeService()
    adapter = GoogleDriveAdapter(service, "root-folder-id", num_retries=5)

    assert adapter.find_file("logs/file.csv") is None

    request = service.files_resource.last_list_request
    assert request is not None
    assert request.execute_kwargs == [{"num_retries": 5}]


def test_upload_file_does_not_retry_non_idempotent_create(tmp_path: Path) -> None:
    local_file = tmp_path / "log.csv"
    local_file.write_text("value\n1\n", encoding="utf-8")
    created = {
        "id": "uploaded-id",
        "name": "log.csv",
        "size": str(local_file.stat().st_size),
        "md5Checksum": "checksum",
        "modifiedTime": "2026-07-31T01:00:00.000Z",
    }
    service = FakeService(create_responses=[created])
    adapter = GoogleDriveAdapter(service, "root-folder-id", num_retries=5)

    uploaded = adapter.upload_file(local_file, "log.csv")

    assert uploaded.id == "uploaded-id"
    assert service.files_resource.create_calls[0]["supportsAllDrives"] is True
    assert service.files_resource.create_requests[0].execute_kwargs == [
        {"num_retries": 0}
    ]


def test_find_file_escapes_backslashes_and_apostrophes_in_query() -> None:
    service = FakeService()
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    assert adapter.find_file(r"folder\owner's.json") is None

    query = service.files_resource.list_calls[0]["q"]
    assert r"folder\\owner\'s.json" in query


def test_probe_root_folder_uses_single_metadata_request_with_configured_retries() -> None:
    service = FakeService()
    adapter = GoogleDriveAdapter(service, "root-folder-id", num_retries=5)

    adapter.probe_root_folder()

    resource = service.files_resource
    assert resource.last_get_kwargs == {
        "fileId": "root-folder-id",
        "fields": "id,mimeType,trashed",
        "supportsAllDrives": True,
    }
    assert resource.last_get_request is not None
    assert resource.last_get_request.execute_kwargs == [{"num_retries": 5}]
    assert resource.get_call_count == 1
    assert resource.last_list_request is None


def test_probe_root_folder_rejects_non_folder_metadata() -> None:
    service = FakeService(
        {
            "id": "root-folder-id",
            "mimeType": "text/csv",
            "trashed": False,
        }
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(ValueError, match="Drive root is not a folder"):
        adapter.probe_root_folder()


@pytest.mark.parametrize(
    "response_order",
    [
        ["stale-id", "active-id"],
        ["active-id", "stale-id"],
    ],
)
def test_find_file_selects_most_recent_duplicate_independent_of_api_order(
    response_order: list[str],
) -> None:
    items = {
        "stale-id": drive_file(
            "stale-id",
            created="2026-07-07T03:14:46.722Z",
            modified="2026-07-07T03:14:46.722Z",
        ),
        "active-id": drive_file(
            "active-id",
            created="2026-07-07T03:14:47.958Z",
            modified="2026-07-27T02:13:42.824Z",
        ),
    }
    service = FakeService(
        list_responses=[{"files": [items[file_id] for file_id in response_order]}]
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    found = adapter.find_file("status.json")

    assert found is not None
    assert found.id == "active-id"


def test_find_file_selects_canonical_duplicate_across_all_pages() -> None:
    stale = drive_file(
        "stale-id",
        created="2026-07-07T03:14:46.722Z",
        modified="2026-07-07T03:14:46.722Z",
    )
    active = drive_file(
        "active-id",
        created="2026-07-07T03:14:47.958Z",
        modified="2026-07-27T02:13:42.824Z",
    )
    service = FakeService(
        list_responses=[
            {"files": [stale], "nextPageToken": "next-page"},
            {"files": [active]},
        ]
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    found = adapter.find_file("status.json")

    assert found is not None
    assert found.id == "active-id"
    assert service.files_resource.list_calls[0]["pageToken"] is None
    assert service.files_resource.list_calls[1]["pageToken"] == "next-page"


def test_upsert_json_updates_most_recent_file_when_duplicates_exist() -> None:
    stale = drive_file(
        "stale-id",
        created="2026-07-07T03:14:46.722Z",
        modified="2026-07-07T03:14:46.722Z",
    )
    active = drive_file(
        "active-id",
        created="2026-07-07T03:14:47.958Z",
        modified="2026-07-27T02:13:42.824Z",
    )
    updated = {**active, "modifiedTime": "2026-07-31T01:00:00.000Z"}
    service = FakeService(
        list_responses=[{"files": [stale, active]}],
        update_responses=[updated],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    resource = service.files_resource
    assert result.id == "active-id"
    assert resource.create_calls == []
    assert len(resource.update_calls) == 1
    assert resource.update_calls[0]["fileId"] == "active-id"
    assert resource.update_calls[0]["supportsAllDrives"] is True
    assert resource.update_calls[0]["body"]["appProperties"] == {
        GoogleDriveAdapter.LOGICAL_PATH_PROPERTY: "status.json",
    }


def test_managed_canonical_remains_stable_when_newer_unmanaged_duplicate_exists() -> None:
    canonical = drive_file(
        "canonical-id",
        created="2026-07-07T03:14:47.958Z",
        modified="2026-07-27T02:13:42.824Z",
        managed_path="status.json",
    )
    newer_duplicate = drive_file(
        "newer-duplicate-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
    )
    service = FakeService(
        list_responses=[{"files": [newer_duplicate, canonical]}]
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    found = adapter.find_file("status.json")

    assert found is not None
    assert found.id == "canonical-id"


@pytest.mark.parametrize("response_order", [["canonical-id", "newer-id"], ["newer-id", "canonical-id"]])
def test_managed_duplicates_choose_oldest_canonical_independent_of_order(
    response_order: list[str],
) -> None:
    items = {
        "canonical-id": drive_file(
            "canonical-id",
            created="2026-07-31T01:00:00.000Z",
            modified="2026-07-31T01:00:02.000Z",
            managed_path="status.json",
        ),
        "newer-id": drive_file(
            "newer-id",
            created="2026-07-31T01:00:01.000Z",
            modified="2026-07-31T01:00:03.000Z",
            managed_path="status.json",
        ),
    }
    service = FakeService(
        list_responses=[{"files": [items[file_id] for file_id in response_order]}]
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    found = adapter.find_file("status.json")

    assert found is not None
    assert found.id == "canonical-id"


@pytest.mark.parametrize("response_order", [["a-id", "b-id"], ["b-id", "a-id"]])
def test_managed_duplicate_timestamp_tie_uses_stable_id_tiebreaker(
    response_order: list[str],
) -> None:
    items = {
        file_id: drive_file(
            file_id,
            created="2026-07-31T01:00:00.000Z",
            modified="2026-07-31T01:00:01.000Z",
            managed_path="status.json",
        )
        for file_id in response_order
    }
    service = FakeService(
        list_responses=[{"files": [items[file_id] for file_id in response_order]}]
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    found = adapter.find_file("status.json")

    assert found is not None
    assert found.id == "a-id"


def test_existing_managed_duplicate_is_trashed_after_canonical_update() -> None:
    canonical = drive_file(
        "canonical-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    duplicate = drive_file(
        "duplicate-id",
        created="2026-07-31T01:00:01.000Z",
        modified="2026-07-31T01:00:01.000Z",
        managed_path="status.json",
    )
    updated = {**canonical, "modifiedTime": "2026-07-31T01:00:02.000Z"}
    service = FakeService(
        list_responses=[{"files": [duplicate, canonical]}],
        update_responses=[
            updated,
            {"id": "duplicate-id", "name": "status.json", "trashed": True},
        ],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    assert result.id == "canonical-id"
    assert service.files_resource.update_calls[0]["fileId"] == "canonical-id"
    assert service.files_resource.update_calls[1]["fileId"] == "duplicate-id"
    assert service.files_resource.update_calls[1]["body"] == {"trashed": True}


def test_existing_canonical_update_failure_does_not_cleanup_duplicate() -> None:
    canonical = drive_file(
        "canonical-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    duplicate = drive_file(
        "duplicate-id",
        created="2026-07-31T01:00:01.000Z",
        modified="2026-07-31T01:00:01.000Z",
        managed_path="status.json",
    )
    service = FakeService(
        list_responses=[{"files": [duplicate, canonical]}],
        update_responses=[RuntimeError("canonical update failed")],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(RuntimeError, match="canonical update failed"):
        adapter.upsert_json("status.json", {"ok": True})

    assert len(service.files_resource.update_calls) == 1
    assert service.files_resource.update_calls[0]["fileId"] == "canonical-id"


def test_upsert_json_requeries_after_create_converges_and_trashes_own_loser() -> None:
    created = drive_file(
        "created-id",
        created="2026-07-31T01:00:00.500Z",
        modified="2026-07-31T01:00:00.500Z",
    )
    racing = drive_file(
        "racing-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    updated = {**racing, "modifiedTime": "2026-07-31T01:00:01.000Z"}
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [created, racing]},
        ],
        create_responses=[created],
        update_responses=[
            updated,
            {"id": "created-id", "name": "status.json", "trashed": True},
        ],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    resource = service.files_resource
    assert result.id == "racing-id"
    assert resource.call_order == ["list", "create", "list", "update", "update"]
    assert len(resource.create_calls) == 1
    assert resource.create_calls[0]["supportsAllDrives"] is True
    assert resource.create_calls[0]["body"]["appProperties"] == {
        GoogleDriveAdapter.LOGICAL_PATH_PROPERTY: "status.json",
    }
    assert resource.create_requests[0].execute_kwargs == [{"num_retries": 0}]
    assert len(resource.update_calls) == 2
    assert resource.update_calls[0]["fileId"] == "racing-id"
    assert resource.update_calls[0]["body"]["appProperties"] == {
        GoogleDriveAdapter.LOGICAL_PATH_PROPERTY: "status.json",
    }
    assert resource.update_calls[1] == {
        "fileId": "created-id",
        "body": {"trashed": True},
        "fields": "id,name,trashed",
        "supportsAllDrives": True,
    }


def test_oldest_own_create_wins_symmetric_race_and_only_other_file_is_trashed() -> None:
    created = drive_file(
        "created-oldest-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    racing = drive_file(
        "racing-newer-id",
        created="2026-07-31T01:00:00.500Z",
        modified="2026-07-31T01:00:00.500Z",
        managed_path="status.json",
    )
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [racing]},
        ],
        create_responses=[created],
        update_responses=[
            {"id": "racing-newer-id", "name": "status.json", "trashed": True},
        ],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    assert result.id == "created-oldest-id"
    assert service.files_resource.call_order == ["list", "create", "list", "update"]
    assert service.files_resource.update_calls[0]["fileId"] == "racing-newer-id"
    assert service.files_resource.update_calls[0]["body"] == {"trashed": True}


@pytest.mark.parametrize("response_order", [["b-id", "a-id"], ["a-id", "b-id"]])
def test_post_create_timestamp_tie_converges_on_lowest_id(
    response_order: list[str],
) -> None:
    items = {
        file_id: drive_file(
            file_id,
            created="2026-07-31T01:00:00.000Z",
            modified="2026-07-31T01:00:00.000Z",
            managed_path="status.json",
        )
        for file_id in response_order
    }
    updated = {**items["a-id"], "modifiedTime": "2026-07-31T01:00:01.000Z"}
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [items[file_id] for file_id in response_order]},
        ],
        create_responses=[items["b-id"]],
        update_responses=[
            updated,
            {"id": "b-id", "name": "status.json", "trashed": True},
        ],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    assert result.id == "a-id"
    assert service.files_resource.update_calls[0]["fileId"] == "a-id"
    assert service.files_resource.update_calls[1]["fileId"] == "b-id"
    assert service.files_resource.update_calls[1]["body"] == {"trashed": True}


def test_two_writers_converge_on_one_live_file_in_symmetric_create_race() -> None:
    service = ConcurrentService()
    adapters = [
        GoogleDriveAdapter(service, "root-folder-id"),
        GoogleDriveAdapter(service, "root-folder-id"),
    ]

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(adapter.upsert_json, "status.json", {"writer": index})
            for index, adapter in enumerate(adapters)
        ]
        results = [future.result(timeout=10) for future in futures]

    live = service.files_resource.live_files()
    assert len(live) == 1
    assert live[0]["id"] == "created-1"
    assert {result.id for result in results} == {"created-1"}


def test_two_writers_converge_when_each_post_create_query_only_sees_rival() -> None:
    service = ConcurrentService(post_visibility="other_only")
    adapters = [
        GoogleDriveAdapter(service, "root-folder-id"),
        GoogleDriveAdapter(service, "root-folder-id"),
    ]

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(adapter.upsert_json, "status.json", {"writer": index})
            for index, adapter in enumerate(adapters)
        ]
        results = [future.result(timeout=10) for future in futures]

    live = service.files_resource.live_files()
    assert len(live) == 1
    assert live[0]["id"] == "created-1"
    assert {result.id for result in results} == {"created-1"}


def test_duplicate_cleanup_failure_does_not_undo_canonical_update() -> None:
    created = drive_file(
        "created-id",
        created="2026-07-31T01:00:00.500Z",
        modified="2026-07-31T01:00:00.500Z",
        managed_path="status.json",
    )
    canonical = drive_file(
        "canonical-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    updated = {**canonical, "modifiedTime": "2026-07-31T01:00:01.000Z"}
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [created, canonical]},
        ],
        create_responses=[created],
        update_responses=[updated, RuntimeError("trash denied")],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    result = adapter.upsert_json("status.json", {"ok": True})

    assert result.id == "canonical-id"
    assert len(service.files_resource.update_calls) == 2


def test_created_duplicate_is_not_trashed_when_canonical_update_fails() -> None:
    created = drive_file(
        "created-id",
        created="2026-07-31T01:00:00.500Z",
        modified="2026-07-31T01:00:00.500Z",
        managed_path="status.json",
    )
    canonical = drive_file(
        "canonical-id",
        created="2026-07-31T01:00:00.000Z",
        modified="2026-07-31T01:00:00.000Z",
        managed_path="status.json",
    )
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [created, canonical]},
        ],
        create_responses=[created],
        update_responses=[RuntimeError("canonical update failed")],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(RuntimeError, match="canonical update failed"):
        adapter.upsert_json("status.json", {"ok": True})

    assert len(service.files_resource.update_calls) == 1
    assert service.files_resource.update_calls[0]["fileId"] == "canonical-id"


def test_duplicate_folder_fails_before_writing_under_ambiguous_parent() -> None:
    status_old = drive_folder(
        "status-old",
        created="2026-07-01T00:00:00.000Z",
        name="status",
    )
    status_new = drive_folder(
        "status-new",
        created="2026-07-02T00:00:00.000Z",
        name="status",
    )
    service = FakeService(
        list_responses=[{"files": [status_new, status_old]}],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(DriveDuplicateError, match="duplicate Drive folders"):
        adapter.upsert_json("status/doctor/pc.json", {"ok": True})

    resource = service.files_resource
    assert resource.create_calls == []
    assert resource.update_calls == []


def test_unique_folders_are_cached_for_repeated_status_updates() -> None:
    status = drive_folder(
        "status-id",
        created="2026-07-01T00:00:00.000Z",
        name="status",
    )
    doctor = drive_folder(
        "doctor-id",
        created="2026-07-01T00:01:00.000Z",
        name="doctor",
    )
    existing = drive_file(
        "doctor-status-id",
        created="2026-07-01T00:02:00.000Z",
        modified="2026-07-31T00:00:00.000Z",
        name="pc.json",
        managed_path="status/doctor/pc.json",
    )
    service = FakeService(
        list_responses=[
            {"files": [status]},
            {"files": [doctor]},
            {"files": [existing]},
            {"files": [existing]},
        ],
        update_responses=[existing, existing],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    first = adapter.upsert_json("status/doctor/pc.json", {"ok": True})
    second = adapter.upsert_json("status/doctor/pc.json", {"ok": True})

    resource = service.files_resource
    assert first.id == second.id == "doctor-status-id"
    assert len(resource.list_calls) == 4
    assert "'root-folder-id' in parents" in resource.list_calls[0]["q"]
    assert "'status-id' in parents" in resource.list_calls[1]["q"]
    assert "'doctor-id' in parents" in resource.list_calls[2]["q"]
    assert "'doctor-id' in parents" in resource.list_calls[3]["q"]
    assert resource.create_calls == []


def test_new_folder_race_fails_before_child_file_is_created() -> None:
    created_folder = drive_folder(
        "status-created",
        created="2026-07-31T01:00:01.000Z",
        name="status",
    )
    racing_folder = drive_folder(
        "status-racing",
        created="2026-07-31T01:00:00.000Z",
        name="status",
    )
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [created_folder, racing_folder]},
        ],
        create_responses=[created_folder],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(DriveDuplicateError, match="duplicate Drive folders"):
        adapter.upsert_json("status/pc.json", {"ok": True})

    resource = service.files_resource
    assert resource.call_order == ["list", "create", "list"]
    assert resource.create_requests[0].execute_kwargs == [{"num_retries": 0}]
    assert resource.update_calls == []


def test_new_folder_race_with_only_rival_visible_fails_before_child_write() -> None:
    created_folder = drive_folder(
        "status-created",
        created="2026-07-31T01:00:01.000Z",
        name="status",
    )
    racing_folder = drive_folder(
        "status-racing",
        created="2026-07-31T01:00:00.000Z",
        name="status",
    )
    service = FakeService(
        list_responses=[
            {"files": []},
            {"files": [racing_folder]},
        ],
        create_responses=[created_folder],
    )
    adapter = GoogleDriveAdapter(service, "root-folder-id")

    with pytest.raises(DriveDuplicateError, match="Drive folder create raced"):
        adapter.upsert_json("status/pc.json", {"ok": True})

    resource = service.files_resource
    assert resource.call_order == ["list", "create", "list"]
    assert resource.update_calls == []


def test_update_file_replaces_content_of_existing_drive_file(tmp_path: Path) -> None:
    local_file = tmp_path / "log.csv"
    local_file.write_text("value\n1\n2\n", encoding="utf-8")
    updated = {
        "id": "existing-id",
        "name": "log.csv",
        "size": str(local_file.stat().st_size),
        "md5Checksum": "new-checksum",
        "modifiedTime": "2026-11-16T01:00:00.000Z",
    }
    service = FakeService(update_responses=[updated])
    adapter = GoogleDriveAdapter(service, "root-folder-id", num_retries=4)

    result = adapter.update_file("existing-id", local_file, "logs/Array_MIC/3203/m/261113/261113_3203.csv")

    call = service.files_resource.update_calls[0]
    assert call["fileId"] == "existing-id"
    assert call["supportsAllDrives"] is True
    assert "media_body" in call
    assert "addParents" not in call and "body" not in call
    assert service.files_resource.update_requests[0].execute_kwargs == [{"num_retries": 4}]
    assert result.id == "existing-id"
    assert result.size == local_file.stat().st_size
    assert result.path == "logs/Array_MIC/3203/m/261113/261113_3203.csv"
