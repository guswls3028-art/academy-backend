"""Verify a printed set before the ordinary OMR engine reads its first page."""

import re

import cv2
import numpy as np

_PRINTED = re.compile(r"H1:[1-9][0-9]{0,18}:[A-F0-9]{14}:[1-4][234]:[A-F0-9]{20}")


def _marker_samples(gray, region):
    yield region
    for scale in (1.5, .75):
        yield cv2.resize(region, None, fx=scale, fy=scale)
    # The printed 26 mm square starts at (12, 20) on landscape A4. After
    # the tolerant scan crops fail, exclude the nearby page number and text.
    # Changing pixel sampling recovers patterns that lose a finder at 200 dpi.
    height, width = gray.shape[:2]
    square = gray[round(height * 18 / 210):round(height * 48 / 210),
                  round(width * 10 / 297):round(width * 40 / 297)]
    if square.size >= 100:
        yield cv2.resize(square, (189, 189), interpolation=cv2.INTER_AREA)  # 30 mm at 160 dpi
        yield cv2.GaussianBlur(square, (5, 5), 1)


def _read_marker(gray):
    height, width = gray.shape[:2]
    region = gray[round(height * .065):round(height * .26), round(width * .018):round(width * .157)]
    if region.size < 100:
        return ""
    # Real sheets have a dark square in this box. Skip the decoder for blank logo margins.
    if np.count_nonzero(region < 100) < region.size * .035:
        return ""
    detector = cv2.QRCodeDetector()
    for sample in _marker_samples(gray, region):
        try:
            value, _, _ = detector.detectAndDecode(sample)
        except (cv2.error, UnicodeError):
            continue
        if _PRINTED.fullmatch(value):
            return value
    return ""


def is_unassembled(image):
    if image is None or getattr(image, "ndim", 0) not in (2, 3):
        return False
    # The top-left mark is on the aligned page, independent of input rotation.
    gray = image if image.ndim == 2 else image[:, :, 1]
    return bool(_read_marker(gray))


def verify_packet(doc, expected):
    count = doc.page_count()
    if not isinstance(expected, list) or not 2 <= count <= 4 or len(expected) != count:
        raise ValueError("답안지 묶음의 쪽수가 다릅니다.")
    for index, marker in enumerate(expected):
        if not isinstance(marker, str) or not _PRINTED.fullmatch(marker):
            raise ValueError("답안지 묶음 번호를 확인해 주세요.")
        width, height = doc.page_dimensions(index)
        if not (835 <= width <= 850 and 588 <= height <= 603):
            raise ValueError("조립한 가로 A4 답안지를 확인해 주세요.")
        image = doc.render_page(index, dpi=200)
        gray = np.asarray(image.convert("L"))
        if _read_marker(gray) != marker and _read_marker(gray[::-1, ::-1]) != marker:
            raise ValueError(f"묶음 {index + 1}쪽을 확인하지 못했습니다. 해당 쪽을 다시 스캔해 주세요.")
