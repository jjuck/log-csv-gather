"""검사기 로그 행 판별 도구.

검사기는 행 시각을 `2026/12/17 01:59:12` 형식으로 쓴다. 그런데 작업자가 로그 CSV를 엑셀로 열고 Ctrl+S로
저장하면, 엑셀이 파일 전체를 자기 표시 형식으로 다시 쓴다.
- 시각: `12/17/2026 1:59` (초가 사라짐. 엑셀/Windows 설정에 따라 `2026-12-17 1:59`일 수도 있다)
- 중국어 항목명: `????` (한국어 Windows 엑셀이 GBK 글자를 저장하지 못함)
- 탭이 든 칸: 따옴표로 감쌈, 규격값: 표시 자릿수로 반올림
- 내용만 지운 행: `,,,,,,` 빈 행으로 남음

이 모듈은 원래 형식 행과 엑셀 형식 행을 구분하고, 둘이 같은 검사인지 비교할 열쇠를 만든다.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime

# 검사기 행 시각 형식: 2026/12/01 00:00:09 (구분자가 - 인 경우도 받는다)
ROW_TIME_RE = re.compile(rb"^(\d{4})[/-](\d{2})[/-](\d{2}) (\d{2}):(\d{2}):(\d{2})")
# 엑셀이 다시 쓴 시각: 월/일/년 또는 년-월-일, 한 자리 시·월·일, 초는 없을 수 있다. 바로 뒤에 쉼표가 온다.
EXCEL_ROW_TIME_RE = re.compile(
    rb"^(?:(\d{1,2})/(\d{1,2})/(\d{4})|(\d{4})[/-](\d{1,2})[/-](\d{1,2})) (\d{1,2}):(\d{2})(?::(\d{2}))?(?=,)"
)
SERIAL_FIELD_INDEX = 3


def is_original_row(line: bytes) -> bool:
    return ROW_TIME_RE.match(line) is not None


def excel_row_time(line: bytes) -> datetime | None:
    """엑셀이 다시 쓴 행이면 그 시각을, 아니면 None을 돌려준다. 원래 형식 행은 None이다."""
    if ROW_TIME_RE.match(line):
        return None
    match = EXCEL_ROW_TIME_RE.match(line)
    if not match:
        return None
    month_first, day_first, year_last, year, month, day, hour, minute, second = match.groups()
    clock = (int(hour), int(minute), int(second) if second else 0)
    if year is not None:
        candidates = [(int(year), int(month), int(day))]
    else:
        # 월/일/년이 기본이고, 지역 설정이 일/월/년이면 순서를 바꿔 본다.
        candidates = [
            (int(year_last), int(month_first), int(day_first)),
            (int(year_last), int(day_first), int(month_first)),
        ]
    for y, mo, d in candidates:
        try:
            return datetime(y, mo, d, *clock)
        except ValueError:
            continue
    return None


def rewritten_row_time(line: bytes) -> datetime | None:
    """이전 합본에서 시각만 검사기 형식으로 바꿔 둔 엑셀 행이면 그 시각을 돌려준다.

    검사기는 칸을 따옴표로 감싸지 않고, 엑셀은 탭이 든 시리얼 칸을 따옴표로 감싼다. 이 흔적으로 구분해,
    나중에 같은 검사의 원래 행이 들어오면 다시 버릴 수 있게 한다.
    """
    match = ROW_TIME_RE.match(line)
    if not match or b'"' not in line:
        return None
    try:
        return datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def is_blank_row(line: bytes) -> bool:
    """엑셀에서 내용만 지운 행(`,,,,,`)이나 빈 줄."""
    return line.strip(b", \t\r\n") == b""


def canonical_excel_row(line: bytes, when: datetime) -> bytes:
    """엑셀 행의 시각 부분을 검사기 형식으로 바꾼다. 사라진 초는 00으로 채운다."""
    match = EXCEL_ROW_TIME_RE.match(line)
    assert match is not None
    return when.strftime("%Y/%m/%d %H:%M:%S").encode("ascii") + line[match.end() :]


def row_key(line: bytes, minute: str) -> tuple[str, object]:
    """원래 행과 엑셀 행이 같은 검사인지 비교하는 열쇠: (분, 시리얼 번호).

    시리얼 번호가 비어 있으면 측정 숫자들로 대신한다(엑셀은 끝자리 0을 지우므로 숫자로 바꿔 비교한다).
    """
    fields = next(csv.reader([line.decode("latin-1")]))
    serial = fields[SERIAL_FIELD_INDEX].strip() if len(fields) > SERIAL_FIELD_INDEX else ""
    if serial:
        return (minute, serial)
    numbers: list[float] = []
    for value in fields[SERIAL_FIELD_INDEX + 1 :]:
        try:
            numbers.append(round(float(value), 3))
        except ValueError:
            continue
    return (minute, tuple(numbers))


def original_row_minute(line: bytes) -> str:
    match = ROW_TIME_RE.match(line)
    assert match is not None
    year, month, day, hour, minute, _second = (part.decode("ascii") for part in match.groups())
    return f"{year}/{month}/{day} {hour}:{minute}"


def excel_row_minute(when: datetime) -> str:
    return when.strftime("%Y/%m/%d %H:%M")
