"""Native layouts with explicit question anchors and corroborating page furniture.

Regions use PDF points. Nothing from a partially recognised document is
committed to the layout: the caller retains the general-purpose splitter.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re


Region = tuple[int, float, float, float, float]
_RANGE = re.compile(r"^(?:※\s*)?[\[【]\s*(\d{1,3})\s*[~～∼–—-]\s*(\d{1,3})\s*[\]】]")
_NUMBER = re.compile(r"^(\d{1,3})\.(?!\d)")
_DAY = re.compile(r"^DAY\s*(\d{1,2})\s*$", re.I)
_END = re.compile(r"^(?:[-─–]\s*끝\s*[-─–]|[※*]\s*확인\s*사항)")


@dataclass
class Item:
    number: int
    day: int | None = None
    section: int = 1
    body: list[Region] = field(default_factory=list)
    context: list[Region] = field(default_factory=list)


@dataclass(frozen=True)
class Line:
    x: float
    y: float
    right: float
    bottom: float
    text: str
    color: int
    size: float


def _lines(page):
    result = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for row in block.get("lines", ()):
            spans = row["spans"]
            value = "".join(s["text"] for s in spans).strip()
            if value:
                result.append(Line(*row["bbox"], value, spans[0]["color"], spans[0]["size"]))
    return sorted(result, key=lambda row: (round(row.y), row.x))


def _range(line):
    match = _RANGE.match(line.text)
    if match and 0 < int(match[1]) < int(match[2]) <= int(match[1]) + 30:
        return int(match[1]), int(match[2])
    return None


def _exam_columns(page):
    """An actual centre rule defines the body even when the top has a student grid."""
    w, h = page.rect.width, page.rect.height
    boxes = [path["rect"] for path in page.get_drawings()]
    rules = [r for r in boxes if r.width < 2 and abs(r.x0 - w / 2) < w * .02 and r.height > h * .55]
    if len(rules) != 1:
        return []
    rule = rules[0]
    frames = [r for r in boxes if r.x0 < w * .15 and r.x1 > w * .85 and r.height > h * .6]
    left = max([0] + [r.x0 + 2 for r in frames])
    right = min([w] + [r.x1 - 2 for r in frames])
    return [(x0, rule.y0 + 2, x1, rule.y1 - 2) for x0, x1 in
            ((left, rule.x0 - 2), (rule.x1 + 2, right))]


def _exam(doc, first, stop):
    questions = []
    active = None
    group = None
    common = []
    for i in range(first, stop):
        page = doc[i]
        if page.rotation:
            return []
        lines = _lines(page)
        if not lines:
            if i == stop - 1:
                break
            return []
        columns = _exam_columns(page)
        if not columns:
            return []
        for side, (left, top, right, bottom) in enumerate(columns):
            rows = [r for r in lines if left <= r.x < right and top <= r.y < bottom]
            if not rows:
                continue
            if i == stop - 1:
                bottom = min([bottom] + [r.y - 12 for r in rows if _END.match(r.text)])
            # The same printed line can contain a number, score and text in
            # different fonts. Only accept a marker at the left column margin.
            anchors = []
            for r in rows:
                if r.x > left + (right - left) * .14 or r.y >= bottom:
                    continue
                span = _range(r)
                number = _NUMBER.match(r.text)
                if span or number:
                    anchors.append((r.y - 3, span, int(number[1]) if number else None))
            # At the first left margin, instructions above the first stem
            # belong to the student grid. Later columns can start mid-sentence.
            start = top
            if i == first and not side:
                if not anchors:
                    return []
                start = max(top, anchors[0][0])
            for cut, span, number in [*anchors, (bottom, None, None)]:
                if active is not None and cut > start + 2 and any(start <= r.y < cut for r in rows):
                    active.append((i, left, start, right, cut))
                start = max(top, cut)
                if span:
                    if span[0] != len(questions) + 1 or group and span[0] <= group[1]:
                        return []
                    group, common = span, []
                    active = common
                elif number:
                    if number != len(questions) + 1:
                        return []
                    item = Item(number)
                    if group and number <= group[1]:
                        item.context = common
                    questions.append(item)
                    active = item.body
    if group and group[1] > len(questions):
        return []
    return questions if len(questions) >= 3 else []


def _workbook_marker(line, width):
    if not (.055 < line.x / width < .095 or .505 < line.x / width < .55):
        return None
    match = re.match(r"^(\d{2})(?!\d)", line.text)
    if not match or not line.color:
        return None
    label = line.color == 0xFFFFFF and line.text == match[1]
    if label or line.size >= 10:
        return int(match[1]), label
    return None


def _workbook(doc, first, stop):
    """Numbering can restart at an explicit DAY or a printed workbook section."""
    items = []
    day = section = None
    section_header = []
    group = None
    common = []
    for i in range(first, stop):
        p = doc[i]
        if p.rotation:
            return []
        w, h = p.rect.width, p.rect.height
        rows = _lines(p)
        header = [r for r in rows if r.y < h * .065]
        day_label = next((int(m[1]) for r in header if (m := _DAY.match(r.text))), None)
        if day_label and day_label != day:
            if group:
                return []
            day, section, section_header = day_label, None, []
        body = [r for r in rows if .068 * h <= r.y < .93 * h]
        markers = [(r, mark) for r in body if (mark := _workbook_marker(r, w))]
        if not markers:
            if body and not any(_DAY.match(r.text) or r.text == "CONTENTS" for r in rows[:6]):
                return []
            continue
        if not day or len({mark[1] for _, mark in markers}) != 1:
            return []
        single = markers[0][1][1]
        if single:
            title = next((r for r in body if r.y < markers[0][0].y and _NUMBER.match(r.text)), None)
            if title:
                section = int(_NUMBER.match(title.text)[1])
                section_header = [(i, w * .06, title.y - 4, w * .94, markers[0][0].y - 6)]
            if section is None or not section_header:
                return []
        else:
            section, section_header = 1, []
        drawings = p.get_drawings()
        separators = [path["rect"] for path in drawings
                      if path["type"] == "s" and path["rect"].height < 1
                      and re.match(r"\[\s*\d", path.get("dashes") or "")]
        columns = [(w * .06, w * .94)] if single else [(w * .06, w * .495), (w * .505, w * .94)]
        for left, right in columns:
            heads = [r for r in body if left <= r.x < right and _range(r)]
            events = [(r.y, r, mark[0]) for r, mark in markers if left <= r.x < right]
            events.extend((r.y, r, None) for r in heads)
            events.sort(key=lambda event: event[0])
            # A long two-column question can finish in the opposite
            # column before the next numbered stem. Never discard it.
            if not single:
                stop_y = events[0][0] - 5 if events else h * .93
                leading = [r for r in body if left <= r.x < right and r.y < stop_y]
                if leading:
                    if (not items or items[-1].day != day or items[-1].body[-1][0] < i - 1
                            or leading[0].y > h * .18 or any(r.right > right for r in leading)):
                        return []
                    items[-1].body.append((i, left, h * .068, right, stop_y))
            for j, (y, row, number) in enumerate(events):
                y0 = y - 5
                y1 = events[j + 1][0] - 5 if j + 1 < len(events) else h * .93
                if j + 1 < len(events):
                    # Exclude a detached full-column dotted divider, never a
                    # word underline, continuous answer blank or passage box.
                    y1 = min([y1] + [r.y0 - 2 for r in separators
                                     if left <= r.x0 and r.x1 <= right
                                     and r.width > (right - left) * .85
                                     and y1 - 15 < r.y0 < y1])
                if y1 <= y0:
                    return []
                # The last word of a long choice can overhang the text box
                # into the gutter. Stop short of the facing column.
                edge = right
                if right < .5 * w:
                    for line in body:
                        if y0 <= line.y < y1 and left <= line.x < right:
                            if line.right > w * .514:
                                return []
                            edge = max(edge, min(w * .514, line.right + 4))
                region = (i, left, y0, edge, y1)
                if number is None:
                    group = _range(row)
                    if j + 1 >= len(events) or events[j + 1][2] != group[0]:
                        return []
                    common = [region]
                    continue
                same = bool(items and (items[-1].day, items[-1].section) == (day, section))
                if number != (items[-1].number + 1 if same else 1):
                    return []
                if not same and items and (day, section) <= (items[-1].day, items[-1].section):
                    return []
                item = Item(number, day, section, [region], section_header)
                if group:
                    if not group[0] <= number <= group[1]:
                        return []
                    if number == group[0]:
                        # Some worksheets print the first prompt above the
                        # shared reading box and the choices below the box.
                        boxes = [path["rect"] for path in drawings
                                 if path["type"] == "s" and left <= path["rect"].x0 < right
                                 and path["rect"].width > (right - left) * .82
                                 and path["rect"].height > h * .05 and y < path["rect"].y0 < y1]
                        if not boxes:
                            return []
                        reading = min(boxes, key=lambda rect: rect.y0)
                        if reading.y1 >= y1 - 3:
                            return []
                        common.append((i, left, reading.y0 - 2, edge, reading.y1 + 2))
                        item.body = [(i, left, y0, edge, reading.y0 - 2),
                                     (i, left, reading.y1 + 2, edge, y1)]
                    item.context = common
                    if number == group[1]:
                        group = None
                items.append(item)
    return items if not group and len(items) >= 2 else []


def detect_numbered_paper(local_path, stop=None):
    import fitz

    with fitz.open(local_path) as doc:
        limit = len(doc) if stop is None else stop
        if not 0 < limit <= min(len(doc), 300):
            return []
        for i in range(min(5, limit)):
            text = re.sub(r"\s+", "", doc[i].get_text()[:400])
            if "과목코드" in text and "학년" in text:
                items = _exam(doc, i, limit)
            elif re.search(r"DAY\d{1,2}.{0,80}?(?:변형문제|실전문제|WORKBOOK)", text, re.I):
                items = _workbook(doc, i, limit)
            else:
                continue
            if not items or len(items) > 500 or any(
                not item.body or len(item.body) + len(item.context) > 12 for item in items
            ):
                return []
            return items
    return []
