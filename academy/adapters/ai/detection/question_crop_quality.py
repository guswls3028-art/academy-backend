"""Conservative diagnostics on final rendered crops. Never change the boxes."""

import logging
import re

import cv2
import numpy as np

logger = logging.getLogger(__name__)
_CHOICES = re.compile(r"^\s*(?:[①-⑤]|[A-E][.)]\s.+[B-E][.)]\s)")


def _edge_crossed(strip):
    """Multiple separated strokes run through both sides, unlike a single page rule."""
    if strip.size == 0:
        return False
    ink = strip < 145
    # Ignore a single page border and isolated speckles. Allow mild scan skew.
    continuous = np.flatnonzero(np.all(cv2.dilate(ink.astype(np.uint8), np.ones((1, 3), np.uint8)), axis=0))
    return len(continuous) >= 6 and continuous[-1] - continuous[0] >= 32


def _cuts_figure(gray, box):
    x, y, w, h = box
    height, width = gray.shape
    band = max(7, min(width, height) // 155)
    if min(w, h) < 6 * band or x < 0 or y < 0:
        return False
    for edge in (y, y + h):
        if band <= edge <= height - band and _edge_crossed(
            gray[edge - band:edge + band, x + band:x + w - band]
        ):
            return True
    for edge in (x, x + w):
        if band <= edge <= width - band and _edge_crossed(
            gray[y + band:y + h - band, edge - band:edge + band].T
        ):
            return True
    return False


def _check_choices(info, boxes, flags):
    sx, sy = info.get("render_scale_x"), info.get("render_scale_y")
    if not sx or not sy:
        return
    for block in info.get("text_blocks") or ():
        if not _CHOICES.match(block.text):
            continue
        x0, x1 = block.x0 * sx, block.x1 * sx
        top, bottom = block.y0 * sy, block.y1 * sy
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
    try:
        gray = cv2.imread(info["image_path"], cv2.IMREAD_GRAYSCALE)
    except (cv2.error, OSError, TypeError):
        logger.warning("CROP_DIAGNOSTIC_READ_FAILED")
        gray = None
    order = sorted(range(len(boxes)), key=lambda i: boxes[i][1])
    for pos, i in enumerate(order):
        x, y, w, h = boxes[i]
        if gray is None or min(w, h) <= 0:
            flags[i].add("image_missing")
            continue
        if i in shared:
            continue
        if _cuts_figure(gray, boxes[i]):
            flags[i].add("figure_clipped")
        for j in order[pos + 1:]:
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
