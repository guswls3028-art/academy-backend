"""Exam-only layout refinements. All coordinates refer to the worker's own render."""
from dataclasses import replace
import re

import cv2
import numpy as np

from academy.adapters.ai.detection.question_fragments import _attach, link_fragments
from academy.domain.tools.question_splitter import _extract_question_number, _extract_shared_question_range


_RANGE = re.compile(
    r"^\s*(?:[※◆▶●]\s*)?(?:[\[【(（［]\s*(?:문항?|Q(?:uestions?)?\.?)?|"
    r"(?:Questions?|문항)\s+)(\s*\d{1,3})\s*번?\s*"
    r"(?:[,，~～∼〜\-–—]|및|to|through)\s*(\d{1,3})\s*번?(?=[\]】)）］\s.:]|$)", re.I,
)
_FOLIO = re.compile(r"(?:(?:page|p\.)\s*)?[-–—]?\s*\d{1,3}(?:\s*(?:/|of)\s*\d{1,3})?\s*[-–—]?", re.I)
_SOLUTION = re.compile(r"(?im)^[ \t]*(?:해설\s*|Q\.?\s*)?[\[(]?(\d{1,3})(?:[.)\]:](?!\d)|번|[ \t]+\S)")


def _normalize_heading(block):
    # Keep the original text untouched for teacher matching. The existing
    # fragment linker still requires a bounded range and consecutive stems.
    match = _RANGE.match(block.text)
    if match:
        return replace(block, text=f"[{match[1]}~{match[2]}]")
    return block


def _is_footer(block, height):
    return block.y0 >= .9 * height and _FOLIO.fullmatch(block.text.strip())


def _opposite_column(page, layout, unique):
    """Recover a left passage mistaken for its first, right-column stem."""
    sx, sy = layout["render_scale_x"], layout["render_scale_y"]
    width, height = layout["page_width"], layout["page_height"]
    numbers = page["numbers"]
    blocks = layout["text_blocks"]
    headings = [b for b in blocks if _extract_shared_question_range(b.text)]
    for heading in headings:
        start, end = _extract_shared_question_range(heading.text)
        if start not in numbers or heading.x1 >= width / 2 or not all(unique.get(n) for n in range(start, end + 1)):
            continue
        index = numbers.index(start)
        group = list(range(start, end + 1))
        if numbers[index:index + len(group)] != group or len(headings) != 1:
            continue
        marks = page.setdefault("shared_passages", [None] * len(page["boxes"]))
        if any(m is not None for m in marks[index:index + len(group)]):
            continue
        stems = [unique[n] for n in group]
        first, second = stems[:2]
        if (any(b.x0 < width / 2 or abs(first.x0 - b.x0) > width * .05 for b in stems)
                or any(a.y1 >= b.y0 for a, b in zip(stems, stems[1:]))):
            continue
        passage = [b for b in blocks if b.x0 < width / 2 and b.y0 >= heading.y0 and not _is_footer(b, height)]
        if (len(passage) < 2 or any(b.x1 > width / 2 for b in passage)
                or any(b is not heading and _extract_question_number(b.text) for b in passage)):
            continue
        # Require the dispatcher to corroborate all following printed stems.
        if any(not (x <= b.x0 * sx < x + w and y <= b.y0 * sy < y + h)
               for b, (x, y, w, h) in zip(stems[1:], page["boxes"][index + 1:])):
            continue
        rect = (
            max(0, int((min(b.x0 for b in passage) - 5) * sx)), max(0, int((heading.y0 - 4) * sy)),
            int(min(width / 2, max(b.x1 for b in passage) + 5) * sx), int((max(b.y1 for b in passage) + 5) * sy),
        )
        left = int((min(b.x0 for b in stems) - 6) * sx)
        page["boxes"][index] = (
            left, max(0, int((first.y0 - 2) * sy)), int(width * sx) - left, int((second.y0 - first.y0) * sy),
        )
        for i in range(index, index + len(group)):
            x, y, w, h = page["boxes"][i]
            if x < left:
                page["boxes"][i] = (left, y, x + w - left, h)
            _attach(page, i, page, rect, before=True)
            marks[i] = (page["page_index"], start, end, *rect, False)


def prepare_exam_regions(pages, infos):
    """Separate a printed passage from the first stem as well as later stems."""
    layouts = []
    for page, info in zip(pages, infos):
        blocks = info.get("text_blocks") or []
        if not blocks or len(blocks) > 1800:
            layouts.append(info)
            continue
        layout = {name: info[name] for name in ("render_scale_x", "render_scale_y", "page_width", "page_height")}
        layout["text_blocks"] = [_normalize_heading(b) for b in blocks]
        # Worker-local only, never serialized in the job result.
        page["_exam_layout"] = layout
        layouts.append(layout)
    link_fragments(pages, layouts)
    for page in pages:
        layout = page.get("_exam_layout")
        if not layout:
            continue
        sx, sy = layout["render_scale_x"], layout["render_scale_y"]
        blocks = layout["text_blocks"]
        anchors = [(b, _extract_question_number(b.text)) for b in blocks if not _extract_shared_question_range(b.text)]
        limits = [b for b in blocks if _extract_shared_question_range(b.text) or _is_footer(b, layout["page_height"])]
        # Only trust unambiguous printed anchors. An exercise step numbered
        # "2." inside question 1 must not truncate the real question.
        unique = {}
        for block, n in anchors:
            if n and n in page["numbers"]:
                unique[n] = block if n not in unique else None
        limits.extend(b for b in unique.values() if b)
        _opposite_column(page, layout, unique)
        marks = page.get("shared_passages")
        for i, (x, y, w, h) in enumerate(page["boxes"]):
            number = page["numbers"][i]
            if not number:
                continue
            stem = unique.get(number)
            if not stem or not (x <= stem.x0 * sx < x + w and y <= stem.y0 * sy < y + h):
                continue
            mark = marks[i] if marks else None
            # A context display box may contain other members of the group.
            # Bound it by the true printed stem, never by a choice or formula.
            top = max(y, int((stem.y0 - 2) * sy)) if mark else y
            bottom = min([y + h] + [
                int((b.y0 - 2) * sy) for b in limits
                if b.y0 > stem.y1 and x <= b.x0 * sx < x + w
            ])
            if bottom < stem.y1 * sy:
                continue
            if mark and mark[-1]:
                source, _, _, left, upper, right, lower, _ = mark
                if source != page["page_index"] or lower > top:
                    continue
                parts = page.setdefault("related_crops", [[] for _ in page["boxes"]])[i]
                parts.append({"source": page["image_path"], "before": True, "bounds": (left, upper, right, lower)})
                marks[i] = (*mark[:-1], False)
            page["boxes"][i] = (x, top, w, bottom - top)


def solution_regions(page, numbers):
    """Find distinct numbered teacher regions, even on pages skipped as answer keys."""
    layout = page.get("_exam_layout")
    if not layout or not numbers:
        return {}
    sx, sy = layout["render_scale_x"], layout["render_scale_y"]
    width, height = layout["page_width"], layout["page_height"]
    anchors = []
    blocks = layout["text_blocks"]
    for b in blocks:
        matches = list(_SOLUTION.finditer(b.text))
        if not matches:
            continue
        if len(matches) > 1 or matches[0].start() > 0:
            return {}
        number = int(matches[0][1])
        if number not in numbers:
            return {}
        anchors.append((number, b))
    if len(anchors) != len(numbers) or {n for n, _ in anchors} != set(numbers) or len(anchors) > 120:
        return {}
    columns = []
    for number, block in sorted(anchors, key=lambda item: item[1].x0):
        if not columns or block.x0 - columns[-1][0][1].x0 > width * .05:
            if columns and block.x0 - columns[-1][0][1].x0 < width * .28:
                return {}
            columns.append([])
        columns[-1].append((number, block))
    bounds = {}
    for i, column in enumerate(columns):
        left = max(0, column[0][1].x0 - 6)
        right = columns[i + 1][0][1].x0 - 8 if i + 1 < len(columns) else width
        column.sort(key=lambda item: item[1].y0)
        rows = [b for b in blocks if left <= b.x0 < right and b.y0 >= column[0][1].y0]
        if any(b.x1 > right + 1 for b in rows):
            return {}
        footer = min((b.y0 for b in rows if _is_footer(b, height)), default=height)
        for j, (number, block) in enumerate(column):
            top = max(0, block.y0 - 2)
            bottom = (column[j + 1][1].y0 if j + 1 < len(column) else footer) - 2
            if bottom < block.y1 or any(b.y0 < bottom < b.y1 - 1 for b in rows):
                continue
            bounds[number] = (int(left * sx), int(top * sy), int((right - left) * sx), int((bottom - top) * sy))
    return bounds


def _ink_span(ink, *, full_length):
    """Ignore a detached, almost full-length margin rule. Never erase internal strokes."""
    counts = ink.sum(axis=1)
    rows = np.flatnonzero(counts)
    if len(rows) < 2:
        return 0, len(ink)
    bands = np.split(rows, np.flatnonzero(np.diff(rows) > 1) + 1)
    for side in (0, -1):
        if len(bands) < 2:
            break
        edge = bands[side]
        gap = bands[1][0] - edge[-1] if side == 0 else edge[0] - bands[-2][-1]
        if (len(edge) <= 6 and counts[edge].max() >= full_length * .88 and gap >= 10
                and min(edge[0], len(ink) - edge[-1]) < len(ink) * .16):
            bands.pop(side)
    return max(0, bands[0][0] - 9), min(len(ink), bands[-1][-1] + 10)


def _ignore_solution_rules(ink):
    """Measure only the content when a gutter meets a distant bottom rule.

    Change the temporary projection mask, never the rendered source. A solution
    region may extend all the way to the next printed number, well past a rule.
    """
    height, width = ink.shape
    # Only a thin stroke running down from the top in the outer gutter. A
    # bottom rule crossing it is allowed, but no adjacent diagram or text.
    columns = np.flatnonzero(ink[0] & (ink.sum(axis=0) >= height * .92))
    if len(columns) and columns[-1] - columns[0] < 6:
        left, right = columns[0], columns[-1] + 1
        if left < width * .08 or right > width * .92:
            adjacent = (ink[:, max(0, left - 9):left].any(axis=1)
                        | ink[:, right:right + 9].any(axis=1))
            cross = np.flatnonzero(adjacent)
            if not len(cross) or (cross[-1] - cross[0] < 6 and cross[0] > height * .8
                                  and ink[cross].sum(axis=1).max() >= width * .8):
                ink[:, left:right] = False
                ink[cross, left:right] = True  # Keep the crossing stroke continuous.

    # Only the last detached band can be an outer rule. Keep answer lines
    # near text, internal separators, table borders and everything below them.
    rows = np.flatnonzero(ink.any(axis=1))
    gaps = np.flatnonzero(np.diff(rows) >= 30)
    if not len(gaps):
        return
    start, end = rows[gaps[-1] + 1], rows[-1] + 1
    if end - start > 6:
        return
    for row in ink[start:end]:
        points = np.flatnonzero(row)
        if len(points) >= width * .8 and points[-1] - points[0] + 1 == len(points):
            ink[start:end] = False
            return


def trim_exam_box(image, box, *, solution=False):
    """Return a subrectangle of the rendered crop, preserving all pixels inside."""
    x, y, w, h = box
    region = image[y:y + h, x:x + w]
    if min(region.shape[:2]) < 30:
        return box
    ink = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY) < 235
    if solution:
        _ignore_solution_rules(ink)
    left, right = _ink_span(ink.T, full_length=ink.shape[0])
    top, bottom = _ink_span(ink[:, left:right], full_length=ink.shape[1])
    return (int(x + left), int(y + top), int(right - left), int(bottom - top))
