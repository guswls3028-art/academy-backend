"""Find crossed-out and check-shaped ink without consulting an answer key."""

from dataclasses import replace

import cv2
import numpy as np

from .types import OMRAnswerV1


def _stroke(gray, box):
    # Normalize the elliptical bubble to a circle of radius ~10, leaving a
    # margin for strokes that extend past a fully shaded bubble.
    cx, cy = box["x"] + box["w"] // 2, box["y"] + box["h"] // 2
    rx, ry = round(.7 * box["w"]), round(.7 * box["h"])
    if min(rx, ry) < 6 or cx < rx or cy < ry or cy + ry >= gray.shape[0] or cx + rx >= gray.shape[1]:
        return None
    patch = gray[cy - ry:cy + ry + 1, cx - rx:cx + rx + 1]
    patch = cv2.resize(patch, (29, 29), interpolation=cv2.INTER_AREA)
    paper = float(np.percentile(patch, 90))
    if paper < 65:
        return None
    ink = (paper - patch.astype(np.float32)) / paper

    def weakest_arm(start, end):
        # Require ink in all four directions. A single slash or printed
        # numeral can be dark in the center but lacks at least one arm.
        return min(
            np.mean([ink[14 + i * y, 14 + i * x - 2:14 + i * x + 3].max() for i in range(start, end + 1)])
            for x, y in ((1, 1), (-1, 1), (-1, -1), (1, -1))
        )

    center = ink[12:17, 12:17].mean()
    if center > .23:
        inner = weakest_arm(4, 6)
        side = min(ink[12:17, 8:10].mean(), ink[12:17, 19:21].mean())
        hollow_cross = inner > .24 and inner - side > .16 and inner > center * .68
        if hollow_cross or (inner > .20 and weakest_arm(9, 12) > .20):
            return "cross"
    # The short arm ends at a low vertex and the long arm rises right.
    short = ink[13:17, 6:10].max(axis=0).mean()
    vertex = ink[18:22, 9:16].max(axis=0).mean()
    long = ink[6:13, 13:22].max(axis=1).mean()
    strength = min(short, vertex, long)
    if strength > .27 and strength - ink[8:12, 8:12].mean() > .15:
        return "check"
    return None


def review_strokes(answer: OMRAnswerV1, gray: np.ndarray) -> OMRAnswerV1:
    """Retain all ink as evidence. Only a teacher can erase a suspected cancellation."""
    raw = answer.raw or {}
    details = raw.get("details") or {}
    marks = {}
    for box in raw.get("bubble_rects") or []:
        label = box["label"]
        if details.get(label, {}).get("local_contrast", 0) < .10:
            continue
        signal = _stroke(gray, box)
        if signal:
            marks[label] = signal
    if not marks:
        return answer
    raw = {**raw, "stroke_marks": marks}
    if "cross" not in marks.values() and set(marks).issubset(answer.detected):
        return replace(answer, raw=raw)
    marked = set(answer.detected).union(marks)
    detected = [box["label"] for box in raw["bubble_rects"] if box["label"] in marked]
    return replace(
        answer, detected=detected, raw=raw, status="ambiguous", confidence=0.0,
        marking="multi" if len(detected) > 1 else "single",
    )
