"""Generated production geometry, no real student images or answer keys."""

import cv2
import numpy as np
import pytest

from academy.adapters.ai.omr.engine import AnswerDetectConfig, detect_omr_answers_v7
from academy.adapters.ai.omr.warp import align_to_a4_landscape
from tests.omr.test_omr_full_pipeline import distort
from tests.omr.test_omr_realuse import build_omr_meta, render_marked_pdf


def fixture(count, dpi, intensity=48):
    meta = build_omr_meta(question_count=count, n_choices=5)
    image = render_marked_pdf(meta, {}, dict(enumerate(range(1, 9))), dpi=dpi)
    sx, sy = image.shape[1] / meta["page"]["width"], image.shape[0] / meta["page"]["height"]
    patterns = []
    for i, q in enumerate(meta["questions"]):
        kind = ["blank", "X", "V", "X+V", "X+fill", "fill", "Xfill", "slash", "multi", "dot"][i % 10]
        ix = (i % 5 + i // 10) % 5
        marks = [(ix, kind.split("+")[0])]
        if "+" in kind:
            marks.append(((ix + 2) % 5, kind.split("+")[1]))
        if kind == "multi":
            marks = [(ix, "fill"), ((ix + 1) % 5, "fill")]
        patterns.append((kind, ix))
        for j, code in marks:
            c = q["choices"][j]
            x, y = round(c["center"]["x"] * sx), round(c["center"]["y"] * sy)
            rx, ry = round(c["radius_x"] * sx), round(c["radius_y"] * sy)
            if code in ("fill", "Xfill", "dot"):
                f = 0.35 if code == "dot" else 0.9
                cv2.ellipse(image, (x, y), (round(rx * f), round(ry * f)), 0, 0, 360, (intensity,) * 3, -1, cv2.LINE_AA)

            def line(p1, p2):
                def pos(p):
                    return (x + round(rx * p[0]), y + round(ry * p[1]))

                cv2.line(image, pos(p1), pos(p2), (intensity,) * 3, max(1, round(0.22 * rx)), cv2.LINE_AA)

            if code.startswith("X"):
                k = 1.25 if code == "Xfill" else 0.85
                line((-k, -k), (k, k))
                line((-k, k), (k, -k))
            if code == "V":
                line((-0.8, -0.1), (-0.2, 0.7))
                line((-0.2, 0.7), (0.9, -0.95))
            if code == "slash":
                line((-0.8, 0.8), (0.8, -0.8))
    return meta, image, patterns


def measure(count, dpi, intensity=48, distorted=False):
    meta, image, patterns = fixture(count, dpi, intensity)
    if distorted:
        image = cv2.rotate(image, cv2.ROTATE_180)
        image = distort(
            image, rotation_deg=1.4, noise_sigma=5, shadow_pct=30, blur_ksize=3, dpi=dpi, rng=np.random.default_rng(34)
        )
        image = cv2.imdecode(cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 68])[1], 1)
    aligned = align_to_a4_landscape(image_bgr=image, meta=meta)
    assert aligned.success
    answers = detect_omr_answers_v7(image_bgr=aligned.image, meta=meta, config=AnswerDetectConfig())
    return answers, patterns


@pytest.mark.parametrize(
    "count,dpi,ink,distorted", [(20, 150, 48, False), (45, 300, 130, True), (60, 200, 45, True), (30, 150, 120, True)]
)
def test_crosses_are_never_silently_accepted_or_erased(count, dpi, ink, distorted):
    answers, patterns = measure(count, dpi, ink, distorted)
    for answer, (kind, index) in zip(answers, patterns, strict=True):
        signals = answer.raw.get("stroke_marks", {})
        label = str(index + 1)
        if "X" in kind:
            assert answer.status == "ambiguous", (kind, answer.to_dict())
            assert signals[label] == "cross"
            assert label in answer.detected
            if "+" in kind:
                assert str((index + 2) % 5 + 1) in answer.detected
        elif kind == "V":
            assert signals.get(label) == "check", (kind, answer.to_dict())
            assert answer.detected == [label]
        elif kind in {"fill", "multi", "blank"}:
            assert not signals, (kind, answer.to_dict())
            assert answer.status == ("blank" if kind == "blank" else "ok")
        elif kind == "slash":
            assert not signals, (kind, answer.to_dict())
