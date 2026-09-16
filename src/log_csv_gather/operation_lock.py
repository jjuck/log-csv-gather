from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - exercised on non-Windows hosts
    import fcntl


class OperationLockUnavailable(RuntimeError):
    def __init__(self, lock_path: Path) -> None:
        super().__init__("another log-csv-gather operation is already running")
        self.lock_path = lock_path


def operation_lock_path(config_path: str | Path) -> Path:
    config_dir = Path(config_path).expanduser().resolve(strict=False).parent
    normalized = str(config_dir).casefold() if os.name == "nt" else str(config_dir)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / "log-csv-gather-locks" / f"{digest}.lock"


class OperationFileLock:
    def __init__(self, config_path: str | Path) -> None:
        self.path = operation_lock_path(config_path)
        self._stream: BinaryIO | None = None

    @property
    def acquired(self) -> bool:
        return self._stream is not None

    def acquire(self) -> None:
        if self._stream is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - exercised on non-Windows hosts
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            raise OperationLockUnavailable(self.path) from exc
        self._stream = stream

    def release(self) -> None:
        stream = self._stream
        if stream is None:
            return
        self._stream = None
        try:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - exercised on non-Windows hosts
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    def __enter__(self) -> "OperationFileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
