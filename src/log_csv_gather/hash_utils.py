from __future__ import annotations

import hashlib
from pathlib import Path


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md5_prefix(path: Path, size: int) -> str:
    """파일 앞부분 size 바이트의 md5. 파일이 더 짧으면 있는 만큼만 계산한다."""
    digest = hashlib.md5()
    remaining = size
    with path.open("rb") as file:
        while remaining > 0:
            chunk = file.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()
