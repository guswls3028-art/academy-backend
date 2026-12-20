"""Conservative diagnostics on final rendered crops. Never change the boxes."""

import logging
import re

import cv2
import numpy as np

logger = logging.getLogger(__name__)
_CHOICES = re.compile(r"^\s*(?:[①-⑤]|[A-E][.)]\s.+[B-E][.)]\s)")


def _edge_crossed(strip):
    """Require separated strokes within the printed area, excluding borders/shadows."""
    if strip.size == 0:
        return False
    band = strip.shape[0] // 2
    margin = max(band, strip.shape[1] // 14)
    ink = strip[:, margin:-margin] < 145
    if not ink.size or ink.mean() > 0.12:
        return False
    continuous = np.flatnonzero(np.all(cv2.dilate(ink.astype(np.uint8), np.ones((1, 3), np.uint8)), axis=0))
    if len(continuous) < 6:
        return False
    groups = np.split(continuous, np.flatnonzero(np.diff(continuous) > 4) + 1)
    fine = [g[0] for g in groups if 3 <= len(g) <= band * 2]
    return len(fine) >= 2 and fine[-1] - fine[0] >= max(32, 4 * band)


def _cuts_figure(gray, box, *, photo=False):
    x, y, w, h = box
    height, width = gray.shape
    frame_y, frame_x = (height // 10, width // 12) if photo else (0, 0)
    band = max(7, min(width, height) // 155)
    if min(w, h) < 6 * band or x < 0 or y < 0:
        return False
    # Exclude page frames, headers and footers before testing a column boundary.
    top, bottom = max(y + band, frame_y), min(y + h - band, height - frame_y)
    left, right = max(x + band, frame_x), min(x + w - band, width - frame_x)
    for edge in (y, y + h):
        if max(band, frame_y) <= edge <= height - max(band, frame_y) and _edge_crossed(
            gray[edge - band:edge + band, left:right]
        ):
            return True
    for edge in (x, x + w):
        if max(band, frame_x) <= edge <= width - max(band, frame_x) and _edge_crossed(
            gray[top:bottom, edge - band:edge + band].T
        ):
            return True
    return False


def choice_rows(info):
    """Keep numeric extents only, for rechecking adjusted display crops."""
    sx, sy = info.get("render_scale_x"), info.get("render_scale_y")
    if not sx or not sy:
        return []
    return [
        (b.x0 * sx, b.x1 * sx, b.y0 * sy, b.y1 * sy, sx, sy)
        for b in info.get("text_blocks") or () if _CHOICES.match(b.text)
    ]


def _check_choices(info, boxes, flags):
    rows = info["choice_rows"] if "choice_rows" in info else choice_rows(info)
    for x0, x1, top, bottom, sx, sy in rows:
        # Assign only to the nearest preceding crop in the same column.
        owners = [(y, i) for i, (x, y, w, _) in enumerate(boxes)
                  if x - sx <= x0 < x + w and y <= top + sy]
        if not owners:
            continue
        _, i = max(owners)
        x, y, w, h = boxes[i]
        if top > y + h + 36 * sy or x1 > x + w + 0.5 * w:
            continue
        if bottom > y + h + 3 * sy or x1 > x + w + 3 * sx:
            flags[i].add("choices_clipped")


def crop_warnings(info, boxes, metadata):
    """Return flags aligned to final boxes, including scan and photo boxes."""
    flags = [set() for _ in boxes]
    if not boxes:
        return []
    shared = {i for i, meta in enumerate(metadata) if meta.get("context_box") or
              any("shared" in flag for flag in meta.get("semantic_flags") or [])}
    _check_choices(info, boxes, flags)
    if len(shared) == len(boxes):
        return [sorted(row) for row in flags] if any(flags) else []
    try:
        gray = cv2.imread(info["image_path"], cv2.IMREAD_GRAYSCALE)
    except (cv2.error, OSError, TypeError):
        logger.warning("CROP_DIAGNOSTIC_READ_FAILED")
        gray = None
    order = sorted(range(len(boxes)), key=lambda i: boxes[i][1])
    for pos, i in enumerate(order):
        x, y, w, h = boxes[i]
        # A diagnostic decode failure alone says nothing about the stored
        # image. Both uploaders check the actual key after persistence.
        if gray is None or min(w, h) <= 0 or i in shared:
            continue
        if _cuts_figure(gray, boxes[i], photo=info.get("paper_type") == "student_answer_photo"):
            flags[i].add("figure_clipped")
        for index in range(pos + 1, len(order)):
            j = order[index]
            a, b, c, d = boxes[j]
            if b >= y + h:
                break
            if j in shared or min(c, d) <= 0:
                continue
            left, right, end = max(x, a), min(x + w, a + c), min(y + h, b + d)
            if (right - left) * (end - b) < 0.3 * min(w * h, c * d):
                continue
            if np.count_nonzero(gray[max(b, 0):end, max(left, 0):right] < 145) >= 32:
                flags[i].add("question_overlap")
                flags[j].add("question_overlap")
    return [sorted(row) for row in flags] if any(flags) else []
