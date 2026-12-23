"""Small allowlist of complete Korean schedule instructions. Never infer omitted mutation scope."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, time, timedelta

from rest_framework.exceptions import ValidationError

_WEEKDAYS = "월화수목금토일"
_DAY = re.compile(
    r"(?:(?P<week>이번|다음)\s*주\s*)?(?P<weekday>[월화수목금토일])요일"
    r"|(?P<relative>오늘|내일|모레)|(?P<absolute>[0-9]{4}-[0-9]{2}-[0-9]{2})"
)
_CLOCK = r"(?:(?:오전|오후)\s*)?[0-9]{1,2}(?::[0-9]{2}|시(?:\s*[0-9]{1,2}분)?)"
_ROOM = r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9_-]{0,39}"
_DURATION = r"[0-9]{1,4}(?:시간|분)"
_CREATE = re.compile(
    rf"(?P<start>{_CLOCK})\s+(?P<span>{_DURATION})\s+(?P<room>{_ROOM})\s+"
    r"(?:정원\s*)?(?P<capacity>[0-9]{1,4})명\s+(?:클리닉\s+)?(?:생성|만들기)"
)
_ACTION = re.compile(
    rf"(?:(?P<start>{_CLOCK})\s+)?(?:(?P<scope>(?!(?:담당자|담당자와|참가자)\s+){_ROOM})\s+)?"
    rf"(?:(?P<distance>{_DURATION})\s*(?P<direction>앞으로|뒤로)(?:\s*이동)?"
    r"|(?P<delete>삭제)|(?P<read>(?:담당자(?:와\s*참가자)?|참가자)?\s*(?:조회|확인)))"
)


@dataclass(frozen=True)
class Instruction:
    operation: str
    dates: tuple[date, ...]
    room: str | None
    start: time | None
    minutes: int = 0
    capacity: int | None = None


def _dates(text, today):
    days = []
    week = None
    while True:
        match = _DAY.match(text)
        if not match:
            raise ValidationError("날짜를 다음 주 화요일, 내일 또는 연-월-일 형식으로 입력해 주세요.")
        if absolute := match["absolute"]:
            try:
                day = date.fromisoformat(absolute)
            except ValueError:
                raise ValidationError("달력에 있는 날짜를 입력해 주세요.") from None
            week = None
        elif relative := match["relative"]:
            day = today + timedelta(days=("오늘", "내일", "모레").index(relative))
            week = None
        else:
            week = match["week"] or week
            if not week:
                raise ValidationError("이번 주 또는 다음 주를 지정해 주세요.")
            offset = 7 if week == "다음" else 0
            day = today + timedelta(days=offset + _WEEKDAYS.index(match["weekday"]) - today.weekday())
        if not 2000 <= day.year <= 2100 or day in days:
            raise ValidationError("2000~2100년 사이의 날짜를 중복 없이 지정해 주세요.")
        days.append(day)
        if len(days) > 20:
            raise ValidationError("날짜는 한 번에 20일까지 입력해 주세요.")
        rest = text[match.end():]
        if rest.lstrip().startswith(","):
            text = rest.lstrip()[1:].lstrip()
        elif rest.startswith(" "):
            return tuple(sorted(days)), rest.strip()
        else:
            raise ValidationError("날짜 뒤에 공백을 두고 작업을 입력해 주세요.")


def _clock(value):
    if not value:
        return None
    numbers = [int(v) for v in re.findall("[0-9]+", value)]
    hours, minutes = numbers[0], numbers[1] if len(numbers) > 1 else 0
    if value.startswith(("오전", "오후")):
        if not 1 <= hours <= 12:
            raise ValidationError("오전·오후는 1시부터 12시까지 지정해 주세요.")
        hours = hours % 12 + (12 if value.startswith("오후") else 0)
    if hours > 23 or minutes > 59:
        raise ValidationError("시각은 00:00부터 23:59까지 입력해 주세요.")
    return time(hours, minutes)


def _minutes(value):
    minutes = int(re.match("[0-9]+", value)[0]) * (60 if value.endswith("시간") else 1)
    if not 1 <= minutes < 1440:
        raise ValidationError("시간은 1분 이상 하루 미만으로 지정해 주세요.")
    return minutes


def parse_instruction(command, today):
    if any(char in command for char in "\r\n;"):
        raise ValidationError("한 번에 한 작업만 입력해 주세요.")
    text = " ".join(unicodedata.normalize("NFC", command).split())
    dates, operation = _dates(text, today)
    if match := _CREATE.fullmatch(operation):
        if not int(match["capacity"]) or match["room"] in ("전체", "전체를"):
            raise ValidationError("강의실 이름과 1명 이상의 정원을 입력해 주세요.")
        return Instruction("create", dates, match["room"], _clock(match["start"]),
                           _minutes(match["span"]), int(match["capacity"]))
    match = _ACTION.fullmatch(operation.replace("전체를 ", "전체 ", 1))
    if not match:
        raise ValidationError("지원하는 예시에서 날짜·장소·시간을 바꿔 한 문장으로 입력해 주세요.")
    scope = match["scope"]
    start = _clock(match["start"])
    if not scope and not match["read"]:
        raise ValidationError("변경할 강의실이나 ‘전체’를 명시해 주세요.")
    if scope and ((scope.endswith("시") and scope[:-1].isdigit()) or scope in ("모두", "전부")):
        raise ValidationError("작업 범위를 강의실이나 ‘전체’로 지정해 주세요.")
    room = None if scope in (None, "전체") else scope
    if match["distance"]:
        shift = _minutes(match["distance"]) * (1 if match["direction"] == "뒤로" else -1)
        return Instruction("move", dates, room, start, shift)
    return Instruction("delete" if match["delete"] else "inspect", dates, room, start)
