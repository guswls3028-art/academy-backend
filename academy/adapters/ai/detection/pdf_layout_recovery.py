"""Recover printed anchors only with independent, repeated layout evidence."""
from __future__ import annotations

import logging
import re
from dataclasses import replace

from academy.domain.tools.question_splitter import (
    QuestionRegion, _extract_question_number, _extract_shared_question_range,
)

logger = logging.getLogger(__name__)
_PROMPT = re.compile(r"\?|시오|다음|옳은|구하|고르|choose|solve|calculate|find\b", re.I)
_OPTION_ROW = re.compile(r"^(?:①.*②|A[.)]\s*.+B[.)])")
_LOOSE = re.compile(r"^(?:Q\s*(\d{1,3})[.)]?|(\d{1,3})\s*번[.)]?|(\d{1,3})|([①-⑳]))\s+(.+)", re.I)
_LABEL = re.compile(r"^(?:Q\s*)?\d{1,3}(?:번)?[.)]?$", re.I)
_BRACKET = re.compile(r"^\[(\d{1,3})\]\s+(.+)")
_KEY = re.compile(r"(?m)^\s*(?:빠른\s*정답|정답표?|정답\s*및\s*해설)\s*$")


def _normal_label(text):
    """An alternative label or the empty string. Never promote bare choice rows."""
    m = _LOOSE.match(text.strip())
    if not m or not _PROMPT.search(m[5]) or _OPTION_ROW.match(text.strip()):
        return ""
    n = int(m[1] or m[2] or m[3]) if not m[4] else ord(m[4]) - ord("①") + 1
    return f"{n}. {m[5]}" if 1 <= n <= 99 else ""


def _number(text):
    return None if _extract_shared_question_range(text) else _extract_question_number(text)


def _join_labels(lines):
    result = []
    for line in lines:
        if result:
            prev = result[-1]
            if (_LABEL.fullmatch(prev.text.strip()) and _PROMPT.search(line.text)
                    and abs(prev.y0 - line.y0) <= 6 and -2 <= line.x0 - prev.x1 <= 28):
                result[-1] = replace(
                    prev, text=f"{prev.text.strip()} {line.text}", x1=line.x1, y1=max(prev.y1, line.y1),
                )
                continue
        result.append(line)
    return result


def _columns(anchors, width):
    columns = []
    for n, b in sorted(anchors, key=lambda row: row[1].x0):
        if not columns or b.x0 - columns[-1][0][1].x0 > width * .045:
            if columns and b.x0 - columns[-1][0][1].x0 < width * .21:
                return []
            columns.append([])
        columns[-1].append((n, b))
    for column in columns:
        column.sort(key=lambda row: row[1].y0)
        for (a, upper), (b, lower) in zip(column, column[1:]):
            if a >= b or lower.y0 - upper.y0 < 44:
                return []
    return columns


def recover_printed_rows(doc, page_index, blocks, width):
    """Split merged rows only if every column has its own anchors and content."""
    if not blocks or len(blocks) > 1800 or any(_KEY.search(b.text) for b in blocks):
        return blocks
    merged = False
    loose = False
    for block in blocks:
        parts = block.text.splitlines()
        loose |= bool(_normal_label(block.text) or _BRACKET.match(block.text.strip())
                      or (parts and _LABEL.fullmatch(parts[0].strip())))
        if len(parts) > 1 and block.x1 - block.x0 > width * .25:
            if sum(bool(_number(s) or _normal_label(s) or _LABEL.fullmatch(s.strip())) for s in parts) >= 2:
                merged = True
    if not (merged or loose):
        return blocks
    lines = blocks
    if merged or any("\n" in b.text and _LABEL.fullmatch(b.text.splitlines()[0].strip()) for b in blocks):
        try:
            groups = doc.extract_text_line_groups(page_index)
        except Exception:
            logger.warning("PDF_GRID_LINES_UNAVAILABLE | page=%d", page_index)
            return blocks
        if len(groups) != len(blocks):
            return blocks
        lines = [line for group in groups for line in group]
    lines = _join_labels(lines)
    if len(lines) > 1800:
        return blocks
    weak = [(i, _normal_label(b.text)) for i, b in enumerate(lines)]
    weak = [(i, label) for i, label in weak if label]
    # [1] next to a formula can otherwise be interpreted as a score. Normalize
    # the detection text only when other stems and the option rows corroborate it.
    if any(re.match(r"^\d{1,3}\.\s", b.text.strip()) for b in lines):
        for i, b in enumerate(lines):
            bracket = _BRACKET.match(b.text.strip())
            if bracket and _PROMPT.search(bracket[2]):
                weak.append((i, f"{int(bracket[1])}. {bracket[2]}"))
    # A numbered owner makes alternatives in its body unsafe. Only an explicit
    # question label in a continuous sequence can supplement a numbered set.
    mixed = False
    if weak:
        mixed = any(_number(b.text) for b in lines)
        if mixed:
            if not all(re.match(r"^(?:Q\s*\d|\d{1,3}\s*번|\[\d+\])", lines[i].text.strip(), re.I) for i, _ in weak):
                return blocks
        elif len(weak) < 2:
            return blocks
        for i, label in weak:
            lines[i] = replace(lines[i], text=label)
    anchors = [(n, b) for b in lines if (n := _number(b.text))]
    if not 2 <= len(anchors) <= 120 or len({n for n, _ in anchors}) != len(anchors):
        return blocks
    if mixed and max(n for n, _ in anchors) - min(n for n, _ in anchors) + 1 != len(anchors):
        return blocks
    columns = _columns(anchors, width)
    if not columns or len(columns) > 3 or (not weak and len(columns) == 1):
        return blocks
    if len(columns) > 1 and columns[0][0][1].x0 > width * .20:
        return blocks
    for i, column in enumerate(columns):
        left = min(b.x0 for _, b in column)
        right = min(b.x0 for _, b in columns[i + 1]) if i + 1 < len(columns) else width
        if i and column[0][0] <= columns[i - 1][0][0]:
            return blocks
        if any(b.x1 > right - 2 for _, b in column):
            return blocks
        if mixed:
            for j, (_, anchor) in enumerate(column):
                if not any(lines[index] is anchor for index, _ in weak):
                    continue
                stop = column[j + 1][1].y0 if j + 1 < len(column) else float("inf")
                if not any(left - 8 <= b.x0 < right and anchor.y0 < b.y0 < stop
                           and _OPTION_ROW.match(b.text.strip()) for b in lines):
                    return blocks
        has_choices = any(left - 8 <= b.x0 < right and b.y0 > column[0][1].y0
                          and _OPTION_ROW.match(b.text.strip()) for b in lines)
        if not (has_choices or all(_PROMPT.search(b.text) for _, b in column)
                or (len(column) >= 2 and len(columns) > 1 and not weak)):
            return blocks
        if weak and not has_choices and any(b.text.lstrip().startswith(tuple("①②③④⑤")) for b in blocks):
            return blocks
    return lines


def recover_grid_regions(page, regions):
    """Handle off-centre and three-column grids without a fixed midpoint split."""
    blocks, width = page["text_blocks"], page["page_width"]
    if len(blocks) > 1800 or any(_extract_shared_question_range(b.text) for b in blocks):
        return regions
    anchors = [(n, b) for b in blocks if (n := _number(b.text))]
    if not 4 <= len(anchors) <= 90 or len({n for n, _ in anchors}) != len(anchors):
        return regions
    columns = _columns(anchors, width)
    if not 2 <= len(columns) <= 3 or any(len(c) < 2 for c in columns):
        return regions
    starts = [min(b.x0 for _, b in c) for c in columns]
    if len(columns) == 2 and starts[1] >= width / 2:
        return regions
    if starts[0] > width * .2 or any(a[0][0] >= b[0][0] for a, b in zip(columns, columns[1:])):
        return regions
    recovered = []
    for i, col in enumerate(columns):
        left = starts[i] - 5
        right = starts[i + 1] - 6 if i + 1 < len(columns) else width
        for j, (number, anchor) in enumerate(col):
            bottom = col[j + 1][1].y0 - 4 if j + 1 < len(col) else page["page_height"]
            rows = [b for b in blocks if left <= b.x0 < right and anchor.y0 - 2 <= b.y0 < bottom]
            if not any(_OPTION_ROW.match(b.text.strip()) for b in rows) or any(b.x1 > right for b in rows):
                return regions
            box = (max(0., left), max(0., anchor.y0 - 4), right,
                   min(bottom, max(b.y1 for b in rows) + 5))
            recovered.append(QuestionRegion(number, box, page["page_index"], semantic_flags=("printed_grid",)))
    return sorted(recovered, key=lambda r: r.number)


def extend_owned_figures(page, regions):
    """Restore a diagram only when a single stem owns its horizontal and vertical band."""
    width, height = page["page_width"], page["page_height"]
    if not regions or not page["figures"] or len(regions) > 120:
        return
    anchors = {n: b for b in page["text_blocks"] if (n := _number(b.text))}
    if len(anchors) < len(regions):
        return
    for x0, y0, x1, y1 in page["figures"]:
        if not (14 <= x1 - x0 <= .94 * width and 12 <= y1 - y0 <= .72 * height):
            continue
        owners = []
        for region in regions:
            b = anchors.get(region.number)
            if b is None or region.context_bbox:
                continue
            left, top, right, bottom = region.bbox
            if (b.y0 < y0 <= bottom + 48 and x0 < right and x1 > left
                    and x0 >= b.x0 - 25 and y1 < height - 4):
                owners.append(region)
        if len(owners) != 1:
            continue
        owner = owners[0]
        left, top, right, bottom = owner.bbox
        if left <= x0 and top <= y0 and x1 <= right and y1 <= bottom:
            continue
        if any(other.number != owner.number and other.number in anchors
               and left <= anchors[other.number].x0 <= max(x1, right)
               and top <= anchors[other.number].y0 < y1 + 3 for other in regions):
            continue
        owner.set_display_bbox((
            max(0., min(left, x0 - 3)), top, min(width, max(right, x1 + 3)),
            min(height, max(bottom, y1 + 3)),
        ))
