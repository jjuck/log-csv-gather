"""다운로드 PC에서 날짜 폴더의 조각 파일(_parts)을 하루치 파일 하나로 합친다.

검사기 로그는 GBK 등 지역 인코딩이라 문자열로 바꾸지 않고 바이트 단위로 다룬다.
- 헤더(첫 검사 행 앞의 줄들: 항목명, Lower/Upper Limit)는 한 번만 넣는다.
- 같은 행은 하나만 남기고, 행 시각 순으로 정렬한다.
- 기존 하루치 파일(예전 방식으로 받은 파일 또는 이전 합본)도 입력에 넣어, 행이 줄어들지 않게 한다.
- 엑셀로 저장된 조각(log_rows 참고)의 행은, 같은 검사(같은 분 + 같은 시리얼)의 원래 형식 행이 있으면 버리고
  없을 때만 시각을 검사기 형식으로 바꿔 남긴다. 나중에 원래 행이 들어오면 다시 합칠 때 바꿔 둔 행을 뺀다.
  내용만 지운 빈 행은 버린다.
- 헤더는 엑셀 흔적이 없는 파일 것을 쓴다(엑셀은 규격값을 반올림해 저장한다).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from log_csv_gather.log_rows import (
    ROW_TIME_RE,
    canonical_excel_row,
    excel_row_minute,
    excel_row_time,
    is_blank_row,
    original_row_minute,
    row_key,
)

PARTS_DIR_NAME = "_parts"


@dataclass(frozen=True)
class MergeResult:
    output_path: Path
    part_count: int
    row_count: int
    first_time: str | None
    last_time: str | None
    excel_rows_kept: int = 0
    excel_rows_dropped: int = 0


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
    header_is_clean = False
    newline = b"\n"
    rows: set[bytes] = set()
    previous_rows: set[bytes] = set()
    excel_rows: list[tuple[bytes, object]] = []
    for index, path in enumerate(inputs):
        data = path.read_bytes()
        if index == 0 and b"\r\n" in data[:4096]:
            newline = b"\r\n"
        split = _split_rows(data)
        clean = not split.excel_rows
        if split.header and (header is None or (clean and not header_is_clean)):
            header = split.header
            header_is_clean = clean
        (previous_rows if path == output_path else rows).update(split.rows)
        excel_rows.extend(split.excel_rows)

    # 조각(_parts)은 지우지 않으므로 엑셀 행의 출처는 매번 조각에서 다시 알 수 있다. 이전 합본에 시각만 바꿔
    # 넣어 둔 엑셀 행은 원래 행처럼 보이므로, 조각의 엑셀 행을 같은 방식으로 바꾼 것과 같으면 원래 행으로 치지 않는다.
    converted = {canonical_excel_row(line, when) for line, when in excel_rows}
    rows.update(previous_rows - converted)

    original_keys = {row_key(line, original_row_minute(line)) for line in rows}
    kept: set[bytes] = set()
    dropped = 0
    for line, when in excel_rows:
        if row_key(line, excel_row_minute(when)) in original_keys:
            dropped += 1
            continue
        kept.add(canonical_excel_row(line, when))
    rows.update(kept)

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
        excel_rows_kept=len(kept),
        excel_rows_dropped=dropped,
    )


def _part_files(date_dir: Path) -> list[Path]:
    parts_dir = date_dir / PARTS_DIR_NAME
    if not parts_dir.is_dir():
        return []
    return sorted(path for path in parts_dir.glob("*.csv") if path.is_file())


@dataclass
class _SplitRows:
    header: list[bytes]
    rows: list[bytes]
    excel_rows: list[tuple[bytes, object]]


def _split_rows(data: bytes) -> _SplitRows:
    lines = data.splitlines()
    # 마지막 줄이 줄바꿈 없이 끝나면 기록 중에 잘린 행일 수 있어 버린다.
    if lines and not data.endswith((b"\n", b"\r")):
        lines = lines[:-1]
    header: list[bytes] = []
    rows: list[bytes] = []
    excel_rows: list[tuple[bytes, object]] = []
    seen_data = False
    for line in lines:
        if ROW_TIME_RE.match(line):
            rows.append(line)
            seen_data = True
            continue
        when = excel_row_time(line)
        if when is not None:
            excel_rows.append((line, when))
            seen_data = True
            continue
        if not seen_data and not is_blank_row(line):
            header.append(line)
    return _SplitRows(header=header, rows=rows, excel_rows=excel_rows)


def _row_time(line: bytes) -> str | None:
    match = ROW_TIME_RE.match(line)
    if not match:
        return None
    year, month, day, hour, minute, second = (part.decode("ascii") for part in match.groups())
    return f"{year}-{month}-{day} {hour}:{minute}:{second}"
