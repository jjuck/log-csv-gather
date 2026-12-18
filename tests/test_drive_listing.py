from __future__ import annotations

import re

from log_csv_gather.drive import GoogleDriveAdapter
from log_csv_gather.scanner import read_first_row_time

FOLDER = GoogleDriveAdapter.FOLDER_MIME_TYPE


class _Request:
    def __init__(self, response):
        self.response = response

    def execute(self, **kwargs):
        return self.response


class TreeFiles:
    """폴더 트리를 흉내 내고, 목록 요청 수를 센다. 한 페이지는 page_size개."""

    def __init__(self, items, page_size=1000):
        self.items = items
        self.page_size = page_size
        self.list_count = 0

    def list(self, q, pageToken=None, **kwargs):
        self.list_count += 1
        parents = set(re.findall(r"'([^']+)' in parents", q))
        matched = [item for item in self.items if set(item["parents"]) & parents]
        start = int(pageToken or 0)
        page = matched[start : start + self.page_size]
        response = {"files": page}
        if start + self.page_size < len(matched):
            response["nextPageToken"] = str(start + self.page_size)
        return _Request(response)


class TreeService:
    def __init__(self, files):
        self._files = files

    def files(self):
        return self._files


def _tree(machines=3, dates=100):
    items = [{"id": "logs", "name": "logs", "mimeType": FOLDER, "parents": ["root"]}]
    items.append({"id": "g", "name": "Array_MIC", "mimeType": FOLDER, "parents": ["logs"]})
    items.append({"id": "t", "name": "3903", "mimeType": FOLDER, "parents": ["g"]})
    expected = []
    for m in range(machines):
        items.append({"id": f"m{m}", "name": f"M{m}", "mimeType": FOLDER, "parents": ["t"]})
        for d in range(dates):
            date = f"26{1 + d // 28:02d}{1 + d % 28:02d}"
            items.append({"id": f"m{m}d{d}", "name": date, "mimeType": FOLDER, "parents": [f"m{m}"]})
            name = f"{date}_3903_000009.csv"
            items.append({"id": f"f{m}-{d}", "name": name, "mimeType": "text/csv", "size": "10", "parents": [f"m{m}d{d}"]})
            expected.append(f"logs/Array_MIC/3903/M{m}/{date}/{name}")
    return items, sorted(expected)


def test_list_files_batches_folders_per_level() -> None:
    items, expected = _tree(machines=3, dates=100)
    files = TreeFiles(items, page_size=50)
    adapter = GoogleDriveAdapter(TreeService(files), "root")

    listed = adapter.list_files("")

    assert [f.path for f in listed] == expected
    # 예전 방식(폴더마다 1회)이면 300회 이상. 단계별로 묶으면 페이지 수만큼만 든다.
    assert files.list_count < 40


def test_read_first_row_time_reads_past_long_headers(tmp_path) -> None:
    path = tmp_path / "a.csv"
    header = b"Time," + b"x," * 9000 + b"\r\nLower,1\r\nUpper,2\r\n"
    path.write_bytes(header + b"2026/12/01 07:01:31,1\r\n")
    assert read_first_row_time(path) == ("070131", True, 0)

    header_only = tmp_path / "b.csv"
    header_only.write_bytes(header)
    assert read_first_row_time(header_only) == (None, True, 0)
