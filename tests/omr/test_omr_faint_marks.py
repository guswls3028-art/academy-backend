"""Known ink on the production PDF geometry. No customer scans or answer key."""
import cv2
import numpy as np
import pytest

from academy.adapters.ai.omr.engine import AnswerDetectConfig, detect_omr_answers_v7
from academy.adapters.ai.omr.warp import align_to_a4_landscape
from tests.omr.test_omr_full_pipeline import distort
from tests.omr.test_omr_realuse import build_omr_meta, render_marked_pdf


def marked_scan(count, dpi):
    meta = build_omr_meta(question_count=count, n_choices=5)
    image = render_marked_pdf(meta, {}, dict(enumerate(range(1, 9))), dpi=dpi)
    sx, sy = image.shape[1] / meta["page"]["width"], image.shape[0] / meta["page"]["height"]
    expected = []
    for i, question in enumerate(meta["questions"]):
        pattern = ("blank", "ordinary", "dot", "second", "erasure", "stroke", "pencil")[i % 7]
        first = i % 5
        indices = [] if pattern == "blank" else [first]
        if pattern in {"second", "erasure", "stroke"}:
            indices.append((first + 2) % 5)
        for j, index in enumerate(indices):
            choice = question["choices"][index]
            cx, cy = round(choice["center"]["x"] * sx), round(choice["center"]["y"] * sy)
            rx, ry = round(choice["radius_x"] * sx), round(choice["radius_y"] * sy)
            if pattern == "pencil" or (pattern == "stroke" and j):
                dx, dy = round(.6 * rx), round(.7 * ry)
                ink = 145 if pattern == "pencil" else 65
                cv2.line(image, (cx - dx, cy + dy), (cx + dx, cy - dy),
                         (ink,) * 3, max(1, round(.14 * rx)), cv2.LINE_AA)
            else:
                ink = (230 if pattern == "erasure" else 217) if j else 65
                if pattern == "dot":
                    rx, ry = round(.35 * rx), round(.35 * ry)
                cv2.ellipse(image, (cx, cy), (rx, ry), 0, 0, 360, (ink,) * 3, -1, cv2.LINE_AA)
        marked = indices[:1] if pattern == "erasure" else indices
        expected.append((pattern, sorted(str(k + 1) for k in marked)))
    return meta, image, expected


def marked_png():
    meta, image, _ = marked_scan(20, 150)
    return meta, cv2.imencode(".png", image)[1].tobytes()


@pytest.mark.parametrize("count,dpi", [(20, 150), (45, 300), (60, 200)])
@pytest.mark.parametrize("scanned", [False, True])
def test_low_coverage_marks_do_not_disappear_or_turn_print_into_ink(count, dpi, scanned):
    meta, image, expected = marked_scan(count, dpi)
    if scanned:
        image = distort(image, rotation_deg=1.4, noise_sigma=5, shadow_pct=30,
                        blur_ksize=3, dpi=dpi, rng=np.random.default_rng(34))
        image = cv2.imdecode(cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 68])[1], 1)
    aligned = align_to_a4_landscape(image_bgr=image, meta=meta)
    assert aligned.success
    answers = detect_omr_answers_v7(
        image_bgr=aligned.image, meta=meta, config=AnswerDetectConfig(review_faint_marks=True),
    )
    for answer, (pattern, values) in zip(answers, expected, strict=True):
        assert answer.detected == values, (pattern, answer.to_dict())
        if pattern == "blank":
            assert answer.status == "blank"
        elif pattern in {"ordinary", "erasure"}:
            assert answer.status == "ok"
        elif pattern in {"second", "dot"}:
            assert answer.status == "ambiguous", (pattern, answer.to_dict())
