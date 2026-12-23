"""Display-only homework grades shared by staff and student projections."""

import re
from decimal import Decimal
from math import isfinite

from rest_framework import serializers


class HomeworkGradeBandSerializer(serializers.Serializer):
    min_percent = serializers.IntegerField(min_value=0, max_value=100)
    label = serializers.CharField(max_length=12)


_LABEL = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣA-Za-z0-9 +−-]{1,12}|[★☆⭐]{1,10}")


def normalize_grade_scale(value):
    if value is None:
        return None
    if not isinstance(value, list) or not 2 <= len(value) <= 10:
        raise ValueError("평가 척도는 2~10단계로 입력해 주세요.")
    bands, labels = [], set()
    previous = 101
    for row in value:
        if not isinstance(row, dict) or set(row) != {"min_percent", "label"}:
            raise ValueError("각 단계에 기준 비율과 표시명을 입력해 주세요.")
        threshold, label = row["min_percent"], row["label"]
        if type(threshold) is not int or not 0 <= threshold < previous:
            raise ValueError("기준 비율은 0~100 사이 정수를 높은 순서대로 중복 없이 입력해 주세요.")
        if not isinstance(label, str) or not _LABEL.fullmatch(label.strip()):
            raise ValueError("표시명은 한글·영문·숫자·공백·+·-·− 1~12자 또는 별 1~10개로 입력해 주세요.")
        label = label.strip()
        if label in labels:
            raise ValueError("단계별 표시명은 서로 달라야 합니다.")
        bands.append({"min_percent": threshold, "label": label})
        previous = threshold
        labels.add(label)
    if previous != 0:
        raise ValueError("마지막 단계의 기준 비율은 0%로 입력해 주세요.")
    return bands


def homework_grade_scale(homework):
    if (
        homework.grading_mode != "SCORE"
        or homework.homework_type != "regular"
        or not isinstance(homework.meta, dict)
    ):
        return None
    try:
        return normalize_grade_scale(homework.meta.get("grade_scale"))
    except ValueError:
        # Legacy free-form metadata must never break grade reports.
        return None


def public_homework_meta(meta):
    if isinstance(meta, dict):
        return {key: value for key, value in meta.items() if key != "grade_scale"}
    return meta


def gradeable_score(score, maximum, status):
    return (
        score is not None and isfinite(score) and 0 <= score <= maximum
        and status not in ("NOT_SUBMITTED", "VIDEO_MAKEUP")
    )


def grade_label(scale, score, maximum):
    if not scale:
        return None
    # Compare thresholds before rounding, including decimal marks on the boundary.
    points = Decimal(str(score)) * 100
    denominator = Decimal(str(maximum))
    return next(row["label"] for row in scale if points >= denominator * row["min_percent"])


def homework_grade_label(homework, result):
    if result is None:
        return None
    scale = homework_grade_scale(homework)
    if not scale:
        return None
    status = result.meta.get("status") if isinstance(result.meta, dict) else None
    maximum = homework.default_max_score
    if gradeable_score(result.score, maximum, status):
        return grade_label(scale, result.score, maximum)
    return None
