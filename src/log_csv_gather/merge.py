"""다운로드 PC에서 날짜 폴더의 조각 파일(_parts)을 하루치 파일 하나로 합친다.

검사기 로그는 GBK 등 지역 인코딩이라 문자열로 바꾸지 않고 바이트 단위로 다룬다.
- 헤더(첫 검사 행 앞의 줄들: 항목명, Lower/Upper Limit)는 한 번만 넣는다.
- 같은 행은 하나만 남기고, 행 시각 순으로 정렬한다.
- 기존 하루치 파일(예전 방식으로 받은 파일 또는 이전 합본)도 입력에 넣어, 행이 줄어들지 않게 한다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from log_csv_gather.scanner import ROW_TIME_RE

PARTS_DIR_NAME = "_parts"


@dataclass(frozen=True)
class MergeResult:
    output_path: Path
    part_count: int
    row_count: int
    first_time: str | None
    last_time: str | None


def merge_needed(date_dir: Path, output_name: str) -> bool:
    parts = _part_files(date_dir)
    if not parts:
        return False
    output_path = date_dir / output_name
    if not output_path.exists():
        return True
    newest_part = max(path.stat().st_mtime for path in parts)
    return newest_part > output_path.stat().st_mtime


def merge_date_dir(date_dir: Path, output_name: str) -> MergeResult | None:
    parts = _part_files(date_dir)
    if not parts:
        return None
    output_path = date_dir / output_name
    inputs = list(parts)
    if output_path.exists():
        inputs.append(output_path)

    header: list[bytes] | None = None
    newline = b"\n"
    rows: set[bytes] = set()
    for index, path in enumerate(inputs):
        data = path.read_bytes()
        if index == 0 and b"\r\n" in data[:4096]:
            newline = b"\r\n"
        file_header, file_rows = _split_rows(data)
        if header is None and file_header:
            header = file_header
        rows.update(file_rows)

    ordered = sorted(rows)
    body = newline.join([*(header or []), *ordered])
    if body:
        body += newline
    temp_path = output_path.with_name(output_path.name + ".part")
    temp_path.write_bytes(body)
    os.replace(temp_path, output_path)
    return MergeResult(
        output_path=output_path,
        part_count=len(parts),
        row_count=len(ordered),
        first_time=_row_time(ordered[0]) if ordered else None,
        last_time=_row_time(ordered[-1]) if ordered else None,
    )


def _part_files(date_dir: Path) -> list[Path]:
    parts_dir = date_dir / PARTS_DIR_NAME
    if not parts_dir.is_dir():
        return []
    return sorted(path for path in parts_dir.glob("*.csv") if path.is_file())


def _split_rows(data: bytes) -> tuple[list[bytes], list[bytes]]:
    lines = data.splitlines()
    # 마지막 줄이 줄바꿈 없이 끝나면 기록 중에 잘린 행일 수 있어 버린다.
    if lines and not data.endswith((b"\n", b"\r")):
        lines = lines[:-1]
    first_row = next((i for i, line in enumerate(lines) if ROW_TIME_RE.match(line)), None)
    if first_row is None:
        return [line for line in lines if line.strip()], []
    rows = [line for line in lines[first_row:] if ROW_TIME_RE.match(line)]
    return lines[:first_row], rows


def _row_time(line: bytes) -> str | None:
    match = ROW_TIME_RE.match(line)
    if not match:
        return None
    year, month, day, hour, minute, second = (part.decode("ascii") for part in match.groups())
    return f"{year}-{month}-{day} {hour}:{minute}:{second}"
