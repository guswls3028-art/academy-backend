"""Independent evidence for one clinic proposal. No Django or provider dependency."""
from __future__ import annotations

import re
from datetime import date, timedelta


_DATE = re.compile(
    r"(?<![\d:])(?:(\d{4})\s*[년./-]\s*)?(\d{1,2})\s*[월./-]\s*(\d{1,2})"
    r"(?![\d:]|\s*시)(?:\s*일(?!요일|정))?"
)
_RELATIVE = ("오늘", "내일", "모레", "글피")
_WEEKDAY = re.compile(r"(?:(이번|다음|다다음)\s*주\s*)?([월화수목금토일])요일")
_NATIVE = ("한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉", "열", "열한", "열두")
_NUMBER = rf"(?:[0-9]+|{'|'.join(_NATIVE)})"
_CLOCK = re.compile(
    rf"(?<![\d:])(?:(오전|오후|아침|저녁|새벽|밤|낮)\s*)?({_NUMBER})"
    r"(?::([0-9]{2})(?![\d:])|\s*시(?!간)(?:\s*(?:(반)|([0-5]?\d)\s*분(?!간|단위|\s*동안)))?)"
)
_DURATION = re.compile(
    rf"({_NUMBER})\s*시간(?:\s*(?:(반)|([0-5]?\d)\s*분))?|([0-9]+)\s*분"
)
_CAPACITY = re.compile(
    rf"(?:(?:정원|최대|인원)(?:은|는)?\s*[:：]?\s*)?({_NUMBER})\s*(?:명|인(?!원))"
    r"|(?:정원|최대|인원)(?:은|는)?\s*[:：]?\s*([0-9]+)(?=$|[\s,.·])"
)


def _number(word: str) -> int:
    return _NATIVE.index(word) + 1 if word in _NATIVE else int(word)


def clinic_day(text: str, today: date) -> tuple[date, str]:
    days = set()
    for year, month, day in _DATE.findall(text):
        current = date(int(year or today.year), int(month), int(day))
        if not year and current < today:
            current = current.replace(year=today.year + 1)
        days.add(current)
    text = _DATE.sub(",", text)
    for offset, word in enumerate(_RELATIVE):
        if word in text:
            days.add(today + timedelta(days=offset))
            text = text.replace(word, ",")
    for week, weekday in _WEEKDAY.findall(text):
        day_number = "월화수목금토일".index(weekday)
        delta = day_number - today.weekday()
        if week:
            days.add(today + timedelta(days=delta + 7 * ("이번", "다음", "다다음").index(week)))
        elif not days:
            days.add(today + timedelta(days=delta % 7))
        elif any(candidate.weekday() != day_number for candidate in days):
            raise ValueError
    if len(days) != 1 or min(days) < today:
        raise ValueError
    return days.pop(), _WEEKDAY.sub(",", text)


def _clock(match: re.Match, inherited: str = "") -> int:
    period, hour, colon_minutes, half, minutes = match.groups()
    hour = _number(hour)
    minute = 30 if half else int(colon_minutes or minutes or 0)
    # 오전 11시~12시 ends at noon. An explicit 오전 12시 still means midnight.
    period = period or (inherited if 1 <= hour < 12 else "")
    if period:
        if not 1 <= hour <= 12 or (period == "밤" and hour == 12):
            raise ValueError
        hour = hour % 12 + (12 if period in ("오후", "저녁", "밤", "낮") else 0)
    if hour > 23 or minute > 59:
        raise ValueError
    return hour * 60 + minute


def clinic_fields(text: str, today: date) -> tuple[dict, str]:
    """Consume each field once so a minute, room or date cannot also prove a headcount."""
    day, text = clinic_day(text, today)
    clocks = list(_CLOCK.finditer(text))
    if len(clocks) not in (1, 2):
        raise ValueError
    first = clocks[0]
    start = _clock(first)
    span = None
    if len(clocks) == 2:
        last = clocks[1]
        if not re.fullmatch(r"\s*(?:부터|에서|[-~–—〜～])\s*", text[first.end():last.start()]):
            raise ValueError
        span = _clock(last, first[1]) - start
    elif re.match(r"\s*까지", text[first.end():]):
        raise ValueError
    text = text[:first.start()] + "," + text[clocks[-1].end():]
    durations = _DURATION.findall(text)
    if len(durations) > 1 or (not durations and span is None):
        raise ValueError
    if durations:
        hours, half, minutes, standalone = durations[0]
        duration = _number(hours or "0") * 60 + (30 if half else int(minutes or standalone or 0))
        if span is not None and span != duration:
            raise ValueError
        span = duration
        text = _DURATION.sub(",", text)
    capacities = _CAPACITY.findall(text)
    if len(capacities) > 1:
        raise ValueError
    capacity = _number(capacities[0][0] or capacities[0][1]) if capacities else None
    if not 5 <= span <= 480 or (capacity is not None and not 1 <= capacity <= 999):
        raise ValueError
    return {
        "date": day.isoformat(), "start_time": f"{start // 60:02d}:{start % 60:02d}",
        "duration_minutes": span, "capacity": capacity,
    }, _CAPACITY.sub(",", text)


def matches_room(text: str, room: str) -> bool:
    """Require the complete room name and reject alternatives or unparsed schedule fields."""
    if not re.fullmatch(r"[가-힣a-zA-Z0-9][가-힣a-zA-Z0-9 _()-]*", room) or room.isdecimal():
        return False
    if (re.search(r"정원|무제한|제한\s*없|또는|아니면|말고|에서$|(?:호|실|관)(?:로|에|으로)$", room)
            or len(re.findall(r"\d+\s*(?:호|강의실|실)", room)) > 1):
        return False
    before, found, after = text.partition(room)
    if not found or room in ("클리닉", "시간", "인원", "장소", "강의실") or re.search(r"\w$", before):
        return False
    rest = re.sub(
        r"클리닉|날짜|일시|일정|수업|장소|강의실|운영|시작|진행|예약|생성|등록|추가|시간|부터|까지|동안|간|에서|으로"
        r"|잡아|만들어|부탁해요|부탁합니다|합니다|해줘|해|주세요|줘|로|에|은|는|을|를|이|가|[\s,.:：·()!]",
        "", before + "," + after,
    )
    return not rest
