from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


logger = logging.getLogger(__name__)


class DriveDuplicateError(RuntimeError):
    pass


@dataclass(frozen=True)
class DriveFile:
    id: str
    path: str
    name: str
    size: int
    md5_checksum: str
    modified_time: str


class DriveAdapter(Protocol):
    def probe_root_folder(self) -> None:
        ...

    def find_file(self, drive_path: str) -> DriveFile | None:
        ...

    def upload_file(self, local_path: Path, drive_path: str) -> DriveFile:
        ...

    def update_file(self, drive_file_id: str, local_path: Path, drive_path: str) -> DriveFile:
        ...

    def list_files(self, prefix: str = "logs/") -> list[DriveFile]:
        ...

    def download_file(self, drive_file_id: str, local_path: Path) -> DriveFile:
        ...

    def upsert_json(self, drive_path: str, data: dict[str, Any]) -> DriveFile:
        ...


class GoogleDriveAdapter:
    FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
    LOGICAL_PATH_PROPERTY = "logCsvGatherPath"
    # 목록 요청 하나에 묶는 상위 폴더 수. Drive 검색식 길이 제한(수 KB) 안에 넉넉히 들어간다.
    LIST_PARENTS_PER_QUERY = 40

    def __init__(self, service: Any, root_folder_id: str, num_retries: int = 3) -> None:
        self.service = service
        self.root_folder_id = root_folder_id
        self.num_retries = num_retries
        self._folder_cache: dict[tuple[str, str], str] = {}

    @classmethod
    def from_config(cls, config: Any) -> "GoogleDriveAdapter":
        service = build_drive_service(config)
        return cls(service, config.drive_root_folder_id, num_retries=config.drive_num_retries)

    def probe_root_folder(self) -> None:
        metadata = self._execute(
            self.service.files().get(
                fileId=self.root_folder_id,
                fields="id,mimeType,trashed",
                supportsAllDrives=True,
            )
        )
        if metadata.get("mimeType") != self.FOLDER_MIME_TYPE:
            raise ValueError(f"Drive root is not a folder: {self.root_folder_id}")
        if metadata.get("trashed") is True:
            raise ValueError(f"Drive root folder is trashed: {self.root_folder_id}")

    def find_file(self, drive_path: str) -> DriveFile | None:
        parent_id, name = self._resolve_parent(drive_path, create=False)
        if parent_id is None:
            return None
        item = self._find_child(parent_id, name, folder=False, logical_path=drive_path)
        if item is None:
            return None
        return self._to_drive_file(item, drive_path)

    def upload_file(self, local_path: Path, drive_path: str) -> DriveFile:
        from googleapiclient.http import MediaFileUpload

        parent_id, name = self._resolve_parent(drive_path, create=True)
        media = MediaFileUpload(str(local_path), mimetype="text/csv", resumable=True)
        body = {"name": name, "parents": [parent_id]}
        item = (
            self.service.files()
            .create(
                body=body,
                media_body=media,
                fields="id,name,size,md5Checksum,modifiedTime",
                supportsAllDrives=True,
            )
        )
        item = self._execute_create(item)
        return self._to_drive_file(item, drive_path)

    def update_file(self, drive_file_id: str, local_path: Path, drive_path: str) -> DriveFile:
        """Replace the content of an existing Drive file, keeping its id and location."""
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(str(local_path), mimetype="text/csv", resumable=True)
        item = self._execute(
            self.service.files().update(
                fileId=drive_file_id,
                media_body=media,
                fields="id,name,size,md5Checksum,modifiedTime",
                supportsAllDrives=True,
            )
        )
        return self._to_drive_file(item, drive_path)

    def list_files(self, prefix: str = "logs/") -> list[DriveFile]:
        clean_prefix = prefix.strip("/")
        if not clean_prefix:
            start_id = self.root_folder_id
            start_path = ""
        else:
            start_id = self._resolve_folder_path(clean_prefix, create=False)
            if start_id is None:
                return []
            start_path = clean_prefix
        return self._list_files_recursive(start_id, start_path)

    def download_file(self, drive_file_id: str, local_path: Path) -> DriveFile:
        from googleapiclient.http import MediaIoBaseDownload

        metadata = (
            self.service.files()
            .get(fileId=drive_file_id, fields="id,name,size,md5Checksum,modifiedTime")
        )
        metadata = self._execute(metadata)
        request = self.service.files().get_media(fileId=drive_file_id)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        # 기존 파일을 갱신할 때 중간에 실패해도 이전 내용이 깨지지 않도록 임시 파일에 받은 뒤 교체한다.
        partial_path = local_path.with_name(local_path.name + ".part")
        try:
            with partial_path.open("wb") as file:
                downloader = MediaIoBaseDownload(file, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk(num_retries=self.num_retries)
            partial_path.replace(local_path)
        finally:
            partial_path.unlink(missing_ok=True)
        return DriveFile(
            id=metadata["id"],
            path="",
            name=metadata["name"],
            size=int(metadata.get("size", 0)),
            md5_checksum=metadata.get("md5Checksum", ""),
            modified_time=metadata.get("modifiedTime", ""),
        )

    def upsert_json(self, drive_path: str, data: dict[str, Any]) -> DriveFile:
        from googleapiclient.http import MediaIoBaseUpload

        parent_id, name = self._resolve_parent(drive_path, create=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

        def media_upload() -> Any:
            return MediaIoBaseUpload(io.BytesIO(payload), mimetype="application/json", resumable=True)

        existing_candidates = self._find_children(parent_id, name, folder=False)
        self._warn_about_duplicates(
            parent_id,
            name,
            folder=False,
            files=existing_candidates,
        )
        existing = (
            self._select_canonical_child(
                existing_candidates,
                folder=False,
                logical_path=drive_path,
            )
            if existing_candidates
            else None
        )
        body = {
            "name": name,
            "appProperties": {self.LOGICAL_PATH_PROPERTY: drive_path},
        }
        if existing:
            item = (
                self.service.files()
                .update(
                    fileId=existing["id"],
                    body=body,
                    media_body=media_upload(),
                    fields="id,name,size,md5Checksum,modifiedTime,createdTime",
                    supportsAllDrives=True,
                )
            )
            item = self._execute(item)
            self._trash_managed_duplicates(
                logical_path=drive_path,
                canonical_id=existing["id"],
                candidates=existing_candidates,
            )
        else:
            body["parents"] = [parent_id]
            item = (
                self.service.files()
                .create(
                    body=body,
                    media_body=media_upload(),
                    fields="id,name,size,md5Checksum,modifiedTime,createdTime",
                    supportsAllDrives=True,
                )
            )
            item = self._execute_create(item)
            created_id = item["id"]
            candidates_by_id = {
                candidate["id"]: candidate
                for candidate in self._find_children(parent_id, name, folder=False)
            }
            created_candidate = candidates_by_id.get(created_id, item)
            candidates_by_id[created_id] = {
                **created_candidate,
                "appProperties": {
                    **created_candidate.get("appProperties", {}),
                    self.LOGICAL_PATH_PROPERTY: drive_path,
                },
            }
            candidates = list(candidates_by_id.values())
            self._warn_about_duplicates(parent_id, name, folder=False, files=candidates)
            canonical = self._select_oldest_child(candidates)
            if canonical["id"] != created_id:
                logger.warning(
                    "Drive JSON create raced at %s; updating canonical file %s instead of %s",
                    drive_path,
                    canonical["id"],
                    created_id,
                )
                item = self._execute(
                    self.service.files().update(
                        fileId=canonical["id"],
                        body={
                            "name": name,
                            "appProperties": {self.LOGICAL_PATH_PROPERTY: drive_path},
                        },
                        media_body=media_upload(),
                        fields="id,name,size,md5Checksum,modifiedTime,createdTime",
                        supportsAllDrives=True,
                    )
                )
            self._trash_managed_duplicates(
                logical_path=drive_path,
                canonical_id=canonical["id"],
                candidates=candidates,
            )
        return self._to_drive_file(item, drive_path)

    def _resolve_parent(self, drive_path: str, create: bool) -> tuple[str | None, str]:
        parts = [part for part in drive_path.split("/") if part]
        if not parts:
            raise ValueError("drive_path must not be empty")
        parent_parts = parts[:-1]
        parent_id = self._resolve_folder_path("/".join(parent_parts), create=create) if parent_parts else self.root_folder_id
        return parent_id, parts[-1]

    def _resolve_folder_path(self, folder_path: str, create: bool) -> str | None:
        current = self.root_folder_id
        for part in [item for item in folder_path.split("/") if item]:
            cached = self._folder_cache.get((current, part))
            if cached:
                current = cached
                continue
            parent_id = current
            child = self._find_child(current, part, folder=True)
            if child is None:
                if not create:
                    return None
                body = {"name": part, "mimeType": self.FOLDER_MIME_TYPE, "parents": [current]}
                child = self._execute_create(
                    self.service.files().create(
                        body=body,
                        fields="id,name,mimeType,createdTime,modifiedTime",
                        supportsAllDrives=True,
                    )
                )
                canonical = self._find_child(current, part, folder=True)
                if canonical is not None and canonical["id"] != child["id"]:
                    raise DriveDuplicateError(
                        "Drive folder create raced under "
                        f"{current} for {part}: created {child['id']}, "
                        f"canonical {canonical['id']}"
                    )
            current = child["id"]
            self._folder_cache[(parent_id, part)] = current
        return current

    def _find_child(
        self,
        parent_id: str,
        name: str,
        folder: bool,
        logical_path: str | None = None,
    ) -> dict[str, Any] | None:
        files = self._find_children(parent_id, name, folder=folder)
        if not files:
            return None
        self._warn_about_duplicates(parent_id, name, folder=folder, files=files)
        if folder and len(files) > 1:
            ids = ",".join(sorted(str(item["id"]) for item in files))
            raise DriveDuplicateError(
                f"duplicate Drive folders under {parent_id} named {name}: {ids}"
            )
        return self._select_canonical_child(
            files,
            folder=folder,
            logical_path=logical_path,
        )

    def _find_children(
        self,
        parent_id: str,
        name: str,
        folder: bool,
    ) -> list[dict[str, Any]]:
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        query = f"name = '{escaped}' and '{parent_id}' in parents and trashed = false"
        if folder:
            query += f" and mimeType = '{self.FOLDER_MIME_TYPE}'"
        else:
            query += f" and mimeType != '{self.FOLDER_MIME_TYPE}'"
        files: list[dict[str, Any]] = []
        page_token = None
        while True:
            response = self._execute(
                self.service.files().list(
                    q=query,
                    spaces="drive",
                    fields=(
                        "nextPageToken,"
                        "files(id,name,size,md5Checksum,modifiedTime,createdTime,mimeType,"
                        "appProperties)"
                    ),
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
            )
            files.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        if not files:
            return []
        return files

    @staticmethod
    def _warn_about_duplicates(
        parent_id: str,
        name: str,
        folder: bool,
        files: list[dict[str, Any]],
    ) -> None:
        if len(files) > 1:
            logger.warning(
                "Duplicate Drive %s entries under %s named %s: ids=%s",
                "folder" if folder else "file",
                parent_id,
                name,
                ",".join(sorted(str(item["id"]) for item in files)),
            )

    def _select_canonical_child(
        self,
        files: list[dict[str, Any]],
        folder: bool,
        logical_path: str | None = None,
    ) -> dict[str, Any]:
        if folder:
            return min(
                files,
                key=lambda item: (
                    item.get("createdTime") or item.get("modifiedTime") or "",
                    str(item["id"]),
                ),
            )
        if logical_path is not None:
            managed = [
                item
                for item in files
                if item.get("appProperties", {}).get(self.LOGICAL_PATH_PROPERTY)
                == logical_path
            ]
            if managed:
                return min(
                    managed,
                    key=lambda item: (
                        item.get("createdTime") or item.get("modifiedTime") or "",
                        str(item["id"]),
                    ),
                )
        return max(
            files,
            key=lambda item: (
                item.get("modifiedTime") or "",
                item.get("createdTime") or "",
                str(item["id"]),
            ),
        )

    @staticmethod
    def _select_oldest_child(files: list[dict[str, Any]]) -> dict[str, Any]:
        return min(
            files,
            key=lambda item: (
                item.get("createdTime") or item.get("modifiedTime") or "",
                str(item["id"]),
            ),
        )

    def _trash_managed_duplicates(
        self,
        logical_path: str,
        canonical_id: str,
        candidates: list[dict[str, Any]],
    ) -> None:
        for candidate in candidates:
            if candidate["id"] == canonical_id:
                continue
            if (
                candidate.get("appProperties", {}).get(self.LOGICAL_PATH_PROPERTY)
                != logical_path
            ):
                continue
            self._trash_created_duplicate(
                canonical_path=logical_path,
                duplicate_id=candidate["id"],
            )

    def _trash_created_duplicate(self, canonical_path: str, duplicate_id: str) -> None:
        try:
            self._execute(
                self.service.files().update(
                    fileId=duplicate_id,
                    body={"trashed": True},
                    fields="id,name,trashed",
                    supportsAllDrives=True,
                )
            )
        except Exception as exc:
            logger.warning(
                "Drive duplicate cleanup failed at %s for %s: %s",
                canonical_path,
                duplicate_id,
                exc,
            )

    def _list_files_recursive(self, folder_id: str, path_prefix: str) -> list[DriveFile]:
        """폴더 아래 모든 파일을 단계별(BFS)로 모은다.

        같은 단계의 폴더 여러 개를 한 번의 목록 요청("'a' in parents or 'b' in parents ...")으로 묻는다.
        날짜 폴더가 수천 개로 늘어도 요청 수는 폴더 수 / LIST_PARENTS_PER_QUERY 수준으로 유지된다.
        """
        files: list[DriveFile] = []
        level: list[tuple[str, str]] = [(folder_id, path_prefix)]
        while level:
            next_level: list[tuple[str, str]] = []
            for start in range(0, len(level), self.LIST_PARENTS_PER_QUERY):
                batch = dict(level[start : start + self.LIST_PARENTS_PER_QUERY])
                parents_query = " or ".join(f"'{parent_id}' in parents" for parent_id in batch)
                for item in self._list_query(f"({parents_query}) and trashed = false"):
                    parent_path = next(
                        (batch[parent_id] for parent_id in item.get("parents", []) if parent_id in batch),
                        None,
                    )
                    if parent_path is None:
                        continue
                    child_path = "/".join(part for part in [parent_path, item["name"]] if part)
                    if item.get("mimeType") == self.FOLDER_MIME_TYPE:
                        next_level.append((item["id"], child_path))
                    else:
                        files.append(self._to_drive_file(item, child_path))
            level = next_level
        files.sort(key=lambda drive_file: (drive_file.path, drive_file.id))
        return files

    def _list_query(self, query: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = None
        while True:
            response = self._execute(
                self.service.files().list(
                    q=query,
                    spaces="drive",
                    fields="nextPageToken,files(id,name,size,md5Checksum,modifiedTime,mimeType,parents)",
                    pageToken=page_token,
                    pageSize=1000,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
            )
            items.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                return items

    @staticmethod
    def _to_drive_file(item: dict[str, Any], drive_path: str) -> DriveFile:
        return DriveFile(
            id=item["id"],
            path=drive_path,
            name=item["name"],
            size=int(item.get("size", 0)),
            md5_checksum=item.get("md5Checksum", ""),
            modified_time=item.get("modifiedTime", ""),
        )

    def _execute(self, request: Any) -> Any:
        return request.execute(num_retries=self.num_retries)

    @staticmethod
    def _execute_create(request: Any) -> Any:
        return request.execute(num_retries=0)


def build_drive_service(config: Any) -> Any:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google.oauth2 import service_account
    from google_auth_oauthlib.flow import InstalledAppFlow
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/drive"]
    timeout_seconds = getattr(config, "drive_timeout_seconds", 60)
    if getattr(config, "service_account_file", None):
        credentials = service_account.Credentials.from_service_account_file(
            str(config.service_account_file),
            scopes=scopes,
        )
        http = httplib2.Http(timeout=timeout_seconds)
        authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
        return build("drive", "v3", http=authorized_http, cache_discovery=False)

    token_file = config.token_file or (config.state_dir / "token.json")
    credentials_file = config.credentials_file or (config.state_dir / "credentials.json")
    credentials = None
    if token_file.exists():
        credentials = Credentials.from_authorized_user_file(str(token_file), scopes)
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            if not credentials_file.exists():
                raise FileNotFoundError(f"Google OAuth credentials file not found: {credentials_file}")
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_file), scopes)
            credentials = flow.run_local_server(port=0)
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(credentials.to_json(), encoding="utf-8")
    http = httplib2.Http(timeout=timeout_seconds)
    authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    return build("drive", "v3", http=authorized_http, cache_discovery=False)
