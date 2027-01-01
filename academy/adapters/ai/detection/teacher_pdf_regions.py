"""Native teacher answer sheets. Rectangles use rendered PDF points in reading order."""
from __future__ import annotations

from dataclasses import dataclass
import re


_EXAM = re.compile(r"^(\d{1,3})\)\s*([①-⑤])\s*[\[【]")
_CHOICE = re.compile(r"정답\s*([①-⑤])")
_DAY = re.compile(r"DAY\s*0*(\d{1,2})", re.I)
_REFERENCE = re.compile(r"\d+\s*(?:강|번)")


@dataclass(frozen=True)
class _Line:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    white: bool


@dataclass(frozen=True)
class _Heading:
    line: _Line
    kind: str
    number: int
    choice: str


def _lines(page, fitz):
    rotation = page.rotation_matrix if page.rotation else None
    result = []
    # Do not unpack the image data in a scanned paper.
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_BLOCKS)["blocks"]:
        for row in block.get("lines", ()):
            spans = row["spans"]
            text = "".join(s["text"] for s in spans).strip()
            if not text:
                continue
            bounds = row["bbox"]
            if rotation is not None:
                bounds = fitz.Rect(bounds) * rotation
            result.append(_Line(text, *bounds, spans[0]["color"] == 0xFFFFFF))
            if len(result) > 1800:
                return []
    return result


def _headings(lines, width, height, day):
    for i, line in enumerate(lines):
        # The source reference after the circled answer distinguishes an exam
        # solution from numbered alternatives and numbered steps in the prose.
        if match := _EXAM.match(line.text):
            if line.x0 < width * .15 or width * .5 < line.x0 < width * .62:
                yield _Heading(line, "exam", int(match[1]), match[2])
            continue
        if (not day or not line.white or not re.fullmatch(r"\d{2}", line.text)
                or i + 1 == len(lines) or not height * .08 < line.y0 < height * .92):
            continue
        # In a workbook the white number tab and its label are separate
        # text runs. Never promote a lone number in a sidebar or summary.
        label = lines[i + 1]
        if abs(label.y0 - line.y0) > 3 or not 0 <= label.x0 - line.x1 <= 14:
            continue
        if match := _CHOICE.fullmatch(label.text):
            yield _Heading(line, "choice", int(line.text), match[1])
        elif _REFERENCE.search(label.text):
            yield _Heading(line, "vocab", int(line.text), "")


def _summary(lines, first):
    """Read only a table above the first heading, never a number in its body."""
    table = {}
    for i, line in enumerate(lines):
        if line.y1 >= first.y0:
            continue
        if m := re.fullmatch(r"(\d{1,3})\s+([①-⑤])", line.text):
            number, choice = int(m[1]), m[2]
        elif re.fullmatch(r"\d{1,3}", line.text) and i + 1 < len(lines):
            nxt = lines[i + 1]
            if not (re.fullmatch(r"[①-⑤]", nxt.text) and abs(line.y0 - nxt.y0) < 3
                    and 0 <= nxt.x0 - line.x1 < 32):
                continue
            number, choice = int(line.text), nxt.text
        else:
            continue
        if number in table:
            return None
        table[number] = choice
    return table


def _column_at(x, width, kind):
    if kind == "vocab":
        return int(x > width * .35) + int(x > width * .645)
    return int(x > width * .50)


def _append(entry, page, rows, figures, bounds):
    """Keep all visible text and nearby diagrams. Avoid the outer frame and column rules."""
    left, top, right, bottom = bounds
    body = [line for line in rows if top <= line.y0 < bottom]
    if not body:
        return
    # In three-column exercises the first line under the lesson reference
    # can be the key. Require a unique, aligned label and actual prose below.
    if (not entry["_regions"] and entry["day"] and not entry["answer"]
            and len(body) >= 4 and body[0].white and _REFERENCE.fullmatch(body[1].text)):
        below = body[2]
        if (not below.white and abs(below.x0 - body[0].x0) <= 6
                and 0 < below.y0 - body[1].y1 < 12
                and (match := _CHOICE.fullmatch(below.text))
                and not any(_CHOICE.match(b.text) for b in body[3:])):
            entry["answer"] = str(ord(match[1]) - ord("①") + 1)
    x0, y0 = min(b.x0 for b in body), min(b.y0 for b in body)
    x1, y1 = max(b.x1 for b in body), max(b.y1 for b in body)
    for a, b, c, d in figures:
        if left <= a < c <= right and top <= b < d <= bottom:
            x0, y0, x1, y1 = min(x0, a), min(y0, b), max(x1, c), max(y1, d)
    rect = (page, max(left, x0 - 4), max(top, y0 - 4), min(right, x1 + 4), min(bottom, y1 + 4))
    entry["_regions"].append(rect)
    if len(entry["_regions"]) > 1 or any(b.y0 >= body[0].y1 for b in body[1:]):
        entry["_has_body"] = True
    if len(entry["text"]) < 2000:
        entry["text"] = "\n".join([entry["text"], *(b.text for b in body)]).strip()[:2000]


def _parts(page, lines, heads, entries, day, section, start, fitz, kind):
    width, height = page.rect.width, page.rect.height
    # The exam frame encloses two columns. Workbooks use a running banner,
    # marginal day tabs and either two explanations or three vocabulary columns.
    edges = (.03, .5, .97) if kind == "exam" else (
        (.057, .35, .645, .943) if kind == "vocab" else (.057, .50, .943)
    )
    top, end = ((.025, .956) if kind == "exam" else (.078, .927))
    top, end = top * height, end * height
    figures = []
    drawing_boxes = [g["rect"] for g in page.get_cdrawings() if "rect" in g]
    drawing_boxes.extend(g["bbox"] for g in page.get_image_info())
    for bounds in drawing_boxes[:512]:
        box = fitz.Rect(bounds)
        if page.rotation:
            box *= page.rotation_matrix
        if box.height >= 2 and box.width > 2:
            figures.append(tuple(box))
    owner = entries[-1] if entries and entries[-1]["day"] == day else None
    for col, (left, right) in enumerate(zip(edges, edges[1:])):
        left, right = width * left + 1, width * right - 1
        rows = [b for b in lines if left <= b.x0 < right and b.x1 <= right + 1 and top <= b.y0 < end]
        marks = [h for h in heads if _column_at(h.line.x0, width, kind) == col]
        # An explanation may continue in the next column or on the left
        # of the next sheet. Follow a filled column only into leading prose.
        if (owner and owner["_regions"] and owner["_regions"][-1][0] >= page.number - 1
                and owner["_regions"][-1][4] > height * .81 and (not marks or marks[0].number != 1)):
            stop = marks[0].line.y0 - 6 if marks else end
            if any(b.y0 < min(stop, height * .15) for b in rows):
                _append(owner, page.number, rows, figures, (left, top, right, stop))
        for i, mark in enumerate(marks):
            if mark.number == 1 and owner and owner["day"] == day:
                section += 1
            next_mark = marks[i + 1] if i + 1 < len(marks) else None
            stop = next_mark.line.y0 - 6 if next_mark else end
            if next_mark and next_mark.number == 1:
                stop = min([stop] + [b.y0 - 2 for b in rows if mark.line.y0 < b.y0 < stop
                                     and re.match(r"^\d\.\s+", b.text)])
            owner = {
                "question_number": mark.number, "page_index": page.number, "day": day, "section": section,
                "answer": str(ord(mark.choice) - ord("①") + 1) if mark.choice else "",
                "text": "", "_regions": [], "_start_page": start,
            }
            _append(owner, page.number, rows, figures, (left, max(top, mark.line.y0 - 6), right, stop))
            entries.append(owner)
    return section


def detect_teacher_pdf(local_path: str) -> list[dict]:
    """Recognize structured teacher sections only. Leave ordinary PDFs to the existing pipeline."""
    import fitz

    entries = []
    start = day = None
    section = 1
    tables = {}
    previous_kind = None
    with fitz.open(local_path) as doc:
        for page in doc:
            width, height = page.rect.width, page.rect.height
            lines = _lines(page, fitz)
            if not lines:
                continue
            if not entries and any(b.y0 < height * .18 and b.x0 > width * .55 and b.y1 - b.y0 >= 12
                                   and b.text.startswith("[") and "해설" in b.text for b in lines):
                start = page.number
            label = next((int(m[1]) for b in lines if b.y0 < height * .1 and b.x0 < width * .18
                          and (m := _DAY.fullmatch(b.text))), None)
            if label and label != day:
                day, section = label, 1
            heads = list(_headings(lines, width, height, day))
            if not heads:
                # A continuation can occupy a whole page without another
                # numbered solution. _parts requires consecutive, full prior
                # columns and text at the top of this one. Skip answer forms.
                if (entries and previous_kind and entries[-1]["day"] == day
                        and not any("OMR" in b.text.upper() for b in lines if b.y0 < height * .15)):
                    _parts(page, lines, [], entries, day, section, start, fitz, previous_kind)
                continue
            kind = heads[0].kind
            if any(h.kind != kind for h in heads):
                return []
            heads.sort(key=lambda h: (_column_at(h.line.x0, width, kind), h.line.y0))
            if kind == "exam":
                day = None
            if not entries:
                if heads[0].number != 1 or not any("해설" in b.text for b in lines):
                    continue
                if kind == "vocab" and len({_column_at(h.line.x0, width, kind) for h in heads}) < 3:
                    continue
                if start is None or start < page.number - 1:
                    start = page.number
            if heads[0].number == 1 and kind != "vocab":
                table = _summary(lines, heads[0].line)
                if table is None or (kind == "exam" and len(table) < 2):
                    return []
                tables[day] = table
            section = _parts(page, lines, heads, entries, day, section, start, fitz, kind)
            previous_kind = kind

    # Check sequence and any independent printed key before pairing. Never
    # synthesize missing entries, silently renumber, or guess ambiguous answers.
    counts = {}
    for item in entries:
        key = item["day"], item["section"]
        number = item["question_number"]
        if (number != counts.get(key, 0) + 1 or not item.pop("_has_body", False)
                or (item["section"] > 1 and item["answer"] and item["day"] in tables)):
            return []
        counts[key] = number
        table = tables.get(item["day"])
        if table and (not item["answer"] or table.get(number) != chr(ord("①") + int(item["answer"]) - 1)):
            return []
    if any(table and len(table) != counts.get((label, 1)) for label, table in tables.items()):
        return []
    return entries
