"""Transient, same-document context for question images. Never read user-supplied paths."""
import re

import numpy as np

from academy.domain.tools.question_splitter import _extract_question_number, _extract_shared_question_range

_CHOICE = re.compile(r"^(?:[①-⑤]|[A-E][.)]\s)")
_MARKER = re.compile(r"[①-⑤]|(?<!\w)[A-E](?=[.)]\s)")
_KEY = re.compile(r"(?m)^\s*(?:빠른\s*정답|정답표?|정답\s*및\s*해설)\s*$")


def _flag(page, index, code):
    if not page.get("quality_flags"):
        page["quality_flags"] = [[] for _ in page["boxes"]]
    flags = page["quality_flags"][index]
    if code not in flags:
        flags.append(code)


def _attach(page, index, source, rect, *, before):
    parts = page.setdefault("related_crops", [[] for _ in page["boxes"]])[index]
    if not any(p["before"] == before for p in parts):
        parts.append({"source": source["image_path"], "bounds": rect, "before": before})


def _shared_context(info, pages, page_index):
    page = pages[page_index]
    blocks = info.get("text_blocks") or []
    numbers = page["numbers"]
    if not numbers or len(blocks) > 1800 or _KEY.search(page.get("page_text") or ""):
        return
    sx, sy = info["render_scale_x"], info["render_scale_y"]
    for heading in blocks:
        group = _extract_shared_question_range(heading.text)
        if not group or group[0] not in numbers:
            continue
        start, end = group
        first = page["boxes"][numbers.index(start)]
        x, y, w, h = first
        # A printed ※ can sit just left of the first question's indentation.
        tolerance = 18 * sx if page.get("_exam_layout") else 0
        if not x - tolerance <= heading.x0 * sx < x + w:
            continue
        stems = [b for b in blocks if heading.y0 < b.y0 and x <= b.x0 * sx < x + w
                 and _extract_question_number(b.text) == start and not _extract_shared_question_range(b.text)]
        if not stems:
            continue
        stem_top = min(b.y0 for b in stems)
        top, bottom = max(0, int((heading.y0 - 4) * sy)), int((stem_top - 2) * sy)
        if bottom <= top or bottom > y + h:
            continue
        left, right = x, x + w
        if page.get("_exam_layout"):
            # The first stem may be much shorter than the English passage.
            # Do not extend it through the next column or into the next stem.
            left = max(0, min(left, int((heading.x0 - 4) * sx)))
            stop = min((a for a, *_ in page["boxes"] if a >= right), default=int(info["page_width"] * sx))
            for line in blocks:
                if heading.y0 <= line.y0 < stem_top and left <= line.x0 * sx < x + w and line.x1 * sx <= stop:
                    right = max(right, min(stop, int((line.x1 + 4) * sx)))
        expected = start
        # A group can cross a column or page. Stop at the first gap, restart,
        # solution page or unnumbered region, even if the next page looks similar.
        for target in pages[page_index:page_index + end - start + 1]:
            if not target["numbers"] or target.get("is_skip_page") or _KEY.search(target.get("page_text") or ""):
                break
            first_index = numbers.index(start) if target is page else 0
            for i in range(first_index, len(target["numbers"])):
                if expected > end or target["numbers"][i] != expected:
                    break
                expected += 1
                a, b, c, d = target["boxes"][i]
                native = target is page and a <= heading.x0 * sx < a + c and b <= heading.y0 * sy and b + d >= bottom
                # Only an explicit printed range followed by consecutive stems establishes
                # provenance. A second heading for one crop makes that evidence ambiguous.
                marks = target.setdefault("shared_passages", [None] * len(target["boxes"]))
                marks[i] = (
                    (page["page_index"], start, end, left, top, right, bottom, native)
                    if marks[i] is None else False
                )
                if native:
                    continue
                _attach(target, i, page, (left, top, right, bottom), before=True)
            else:
                if expected <= end:
                    continue
            break


def _markers(blocks):
    return "".join(mark for b in sorted(blocks, key=lambda b: (b.y0, b.x0))
                   for mark in _MARKER.findall(b.text))


def _continued_choices(prev, page, info, prev_info):
    if not prev["boxes"] or not page["boxes"] or not info.get("text_blocks"):
        return
    if page.get("is_skip_page") or _KEY.search(page.get("page_text") or ""):
        return
    sx, sy = info["render_scale_x"], info["render_scale_y"]
    top = min(y for _, y, _, _ in page["boxes"])
    leading = [b for b in info["text_blocks"] if b.y1 * sy <= top and _CHOICE.match(b.text.strip())]
    if not leading:
        return
    n = page["numbers"][0]
    if not n or n - 1 not in prev["numbers"]:
        _flag(page, 0, "continuation_uncertain")
        return
    index = prev["numbers"].index(n - 1)
    x, y, w, h = prev["boxes"][index]
    rows = [b for b in (prev_info.get("text_blocks") or [])
            if x <= b.x0 * prev_info["render_scale_x"] < x + w
            and y <= b.y0 * prev_info["render_scale_y"] < y + h and _CHOICE.match(b.text.strip())]
    prefix = _markers(rows)
    sequence = prefix + _markers(leading)
    has_choices = any(x <= a < x + w and y <= b < y + h for a, _, b, *_ in prev.get("choice_rows", []))
    if (index != len(prev["boxes"]) - 1 or (has_choices and not prefix)
            or sequence not in {"①②③", "①②③④", "①②③④⑤", "ABCD", "ABCDE"}):
        _flag(prev, index, "continuation_uncertain")
        return
    rect = (
        max(0, int((min(b.x0 for b in leading) - 4) * sx)),
        max(0, int((min(b.y0 for b in leading) - 4) * sy)),
        int((max(b.x1 for b in leading) + 4) * sx),
        min(top, int((max(b.y1 for b in leading) + 4) * sy)),
    )
    _attach(prev, index, page, rect, before=False)
    _flag(prev, index, "continued_choices")


def link_fragments(pages, infos):
    for i, (page, info) in enumerate(zip(pages, infos)):
        if not info.get("text_blocks"):
            continue
        _shared_context(info, pages, i)
        if i:
            _continued_choices(pages[i - 1], page, info, infos[i - 1])


def compose_crop(body, parts, read_image):
    """Stack disjoint pieces, preserving the original scale. Bound output allocation."""
    if not parts:
        return body
    tiles = [body]
    for part in parts:
        source = read_image(part["source"])
        if source is None:
            return None
        x0, y0, x1, y1 = part["bounds"]
        tile = source[max(0, y0):y1, max(0, x0):x1]
        if not tile.size:
            return None
        tiles.insert(0 if part["before"] else len(tiles), tile)
    gap = 12
    width = max(t.shape[1] for t in tiles)
    height = sum(t.shape[0] for t in tiles) + (len(tiles) - 1) * gap
    if width * height > 24_000_000:
        return None
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    y = 0
    for tile in tiles:
        canvas[y:y + tile.shape[0], :tile.shape[1]] = tile
        y += tile.shape[0] + gap
    return canvas
