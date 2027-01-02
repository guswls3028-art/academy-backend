# PATH: apps/domains/students/services/school.py
"""
학교명(XX초, XX중, XX고)으로 school_type 및 school 필드 자동 정리.
school_level_mode 기반 validation 헬퍼 포함.
"""
from typing import Tuple

# ELEMENTARY / MIDDLE / HIGH
SchoolType = str

# 학교급별 허용 학년 범위
GRADE_RANGE: dict[str, tuple[int, int]] = {
    "ELEMENTARY": (1, 6),
    "MIDDLE": (1, 3),
    "HIGH": (1, 3),
}

ALL_SCHOOL_TYPES = {"ELEMENTARY", "MIDDLE", "HIGH"}


def get_valid_school_types(school_level_mode: str | None = None) -> set[str]:
    """school_level_mode에 따른 허용 학교급 반환."""
    mode = (school_level_mode or "middle_high").lower()
    if mode == "elementary_middle":
        return {"ELEMENTARY", "MIDDLE"}
    # 중고등은 주 대상이다. 초등 영재반도 같은 학생 명단에 등록한다.
    if mode == "middle_high":
        return ALL_SCHOOL_TYPES.copy()
    return {"MIDDLE", "HIGH"}


def get_valid_grades(school_type: str) -> set[int]:
    """school_type에 따른 허용 학년 set 반환."""
    lo, hi = GRADE_RANGE.get(school_type, (1, 3))
    return set(range(lo, hi + 1))


def get_max_grade(school_type: str) -> int:
    """school_type의 최대 학년 반환."""
    _, hi = GRADE_RANGE.get(school_type, (1, 3))
    return hi


def is_valid_grade(school_type: str, grade: int | None) -> bool:
    """학년이 해당 school_type에 유효한지 확인."""
    if grade is None:
        return True
    lo, hi = GRADE_RANGE.get(school_type, (1, 3))
    return lo <= grade <= hi


def normalize_school_from_name(
    school_name: str | None,
    school_type_from_input: str | None = None,
) -> Tuple[SchoolType, str | None, str | None, str | None]:
    """엑셀 검토와 같은 학교명 끝말을 우선하고, 모호하면 지정 학교급을 유지한다."""
    name = (school_name or "").strip() or None
    school_type = (school_type_from_input or "HIGH").upper()
    if name and name.endswith(("초등학교", "초")):
        school_type = "ELEMENTARY"
    elif name and name.endswith(("중학교", "중")):
        school_type = "MIDDLE"
    elif name and name.endswith(("고등학교", "고")):
        school_type = "HIGH"
    elif school_type not in ALL_SCHOOL_TYPES:
        school_type = "HIGH"

    return (
        school_type,
        name if school_type == "ELEMENTARY" else None,
        name if school_type == "HIGH" else None,
        name if school_type == "MIDDLE" else None,
    )
