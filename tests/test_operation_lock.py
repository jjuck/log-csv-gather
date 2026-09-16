from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from log_csv_gather.operation_lock import OperationFileLock, OperationLockUnavailable, operation_lock_path


def test_operation_lock_is_shared_by_configs_in_the_same_directory(tmp_path: Path) -> None:
    uploader = tmp_path / "active.yaml"
    downloader = tmp_path / "production.downloader.yaml"

    assert operation_lock_path(uploader) == operation_lock_path(downloader)


def test_operation_lock_rejects_another_process_and_is_reusable(tmp_path: Path) -> None:
    config_path = tmp_path / "active.yaml"
    child_code = """
import sys
from log_csv_gather.operation_lock import OperationFileLock

lock = OperationFileLock(sys.argv[1])
lock.acquire()
print("ready", flush=True)
sys.stdin.readline()
lock.release()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", child_code, str(config_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdin is not None

    try:
        assert process.stdout.readline().strip() == "ready"
        with pytest.raises(OperationLockUnavailable):
            OperationFileLock(config_path).acquire()
    finally:
        process.stdin.write("\n")
        process.stdin.flush()
        process.communicate(timeout=5)

    with OperationFileLock(config_path) as lock:
        assert lock.acquired is True
    assert lock.acquired is False
