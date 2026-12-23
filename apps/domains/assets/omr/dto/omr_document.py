# apps/domains/assets/omr/dto/omr_document.py
"""
OMR Document DTO — 렌더링용 문서 모델 (SSOT)

preview(HTML)와 PDF가 동일한 이 모델을 입력으로 사용한다.
좌표/레이아웃 상수는 meta_generator.py에 유지 — 여기에 복제하지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Optional

from apps.domains.assets.omr.services.meta_generator import (
    MAX_MC_QUESTIONS,
    build_essay_score_grid_metadata,
    essay_score_column_ranges,
    validate_layout,
)


DECORATIVE_ESSAY_COUNT = 5
MAX_ESSAY_QUESTIONS = 20
MAX_MC_WITH_OPTIONAL_ESSAY_AREA = 40


@dataclass(frozen=True)
class OMRDocument:
    """OMR 답안지 렌더링에 필요한 모든 콘텐츠 데이터."""

    # -- 시험 정보 --
    exam_title: str  # "제1회 단원평가"
    lecture_name: str = ""  # "수학"
    session_name: str = ""  # "1차시"

    # -- 문항 구성 --
    mc_count: int = 20  # 0~MAX_MC_QUESTIONS
    essay_count: int = 0  # 0~MAX_ESSAY_QUESTIONS
    n_choices: int = 5  # 4 or 5
    include_optional_essay_area: bool = True
    decorative_essay_count: int = DECORATIVE_ESSAY_COUNT
    choice_question_numbers: tuple[int, ...] = ()
    essay_question_numbers: tuple[int, ...] = ()
    essay_numbering: str = "continuous"
    # Teacher score strips from the exam's OMR contract (meta_generator SSOT).
    # Only a matching, scan-enabled exam sheet carries the layout signature.
    essay_score_marks: tuple[dict[str, Any], ...] = ()
    essay_score_questions: tuple[dict[str, Any], ...] = ()
    essay_score_layout_marks: tuple[dict[str, Any], ...] = ()
    print_essay_score_grid_by_default: bool = True

    # -- 테넌트 브랜딩 --
    logo_url: Optional[str] = None  # presigned URL (HTML preview용)
    logo_key: Optional[str] = None  # R2 Admin 원본 키 (PDF가 preview와 같은 원본을 사용)
    logo_bytes: Optional[bytes] = None  # 로고 바이너리 (PDF 렌더용)
    logo_mime: Optional[str] = None  # "image/png" 등
    logo_variant: Optional[str] = None  # 코드로 그리는 인쇄용 브랜드 로고
    brand_color: Optional[str] = None  # 테넌트 프라이머리 컬러 (e.g. "#3B82F6")

    choice_symbols: str = "digits"
    identifier_label: str = "auto"
    print_note: str = ""
    label_offset: int = 0

    @property
    def bubble_labels(self) -> tuple[str, ...]:
        symbols = {"latin": "ABCDE", "korean": "가나다라마", "ox": "OX"}.get(self.choice_symbols, "12345")
        return tuple(symbols) + ("",) * (self.n_choices - len(symbols))

    @property
    def identifier_text(self) -> tuple[str, str, str]:
        if self.identifier_label == "code":
            return ("학생 식별번호 (OMR 코드 8자리)", "학원에 등록한 OMR 코드 8자리를 적어주세요.",
                    "코드를 모르면 선생님께 확인해 주세요.")
        if self.identifier_label in {"student", "parent"}:
            who = "학생" if self.identifier_label == "student" else "보호자"
            return (f"{who} 전화번호 뒤 8자리", f"등록한 {who} 번호 뒤 8자리를 적어주세요.",
                    "번호가 없거나 바뀌었다면 선생님께 확인해 주세요.")
        return ("학생 식별번호 (전화번호 뒤 8자리)", "전화번호는 본인 휴대폰 번호 뒤 8자리를 적어주세요.",
                "휴대폰이 없으면 부모님 번호 뒤 8자리를 적어주세요.")

    @property
    def display_choice_question_numbers(self) -> tuple[int, ...]:
        return tuple(n + self.label_offset for n in self.resolved_choice_question_numbers)

    def with_logo_bytes(
        self, logo_bytes: Optional[bytes], logo_mime: Optional[str] = None
    ) -> OMRDocument:
        """로고 바이너리가 추가된 새 인스턴스를 반환."""
        return replace(self, logo_bytes=logo_bytes, logo_mime=logo_mime)

    def with_paper_score_grid(self) -> OMRDocument:
        """Print bubbles for handwriting without signing this sheet for score recognition."""
        grid = build_essay_score_grid_metadata(
            choice_numbers=list(self.resolved_choice_question_numbers),
            essay_numbers=list(self.resolved_essay_question_numbers),
        )
        return replace(
            self, essay_score_questions=tuple(grid["essay_score_questions"]),
            essay_score_layout_marks=(), essay_score_marks=(),
        )

    @property
    def render_essay_count(self) -> int:
        if self.essay_count > 0:
            return self.essay_count
        if self.can_include_optional_essay_area and self.include_optional_essay_area:
            return self.decorative_essay_count
        return 0

    @property
    def resolved_choice_question_numbers(self) -> tuple[int, ...]:
        return self.choice_question_numbers or tuple(range(1, self.mc_count + 1))

    @property
    def resolved_essay_question_numbers(self) -> tuple[int, ...]:
        if self.essay_count <= 0:
            return ()
        return self.essay_question_numbers or tuple(
            range(self.mc_count + 1, self.mc_count + self.essay_count + 1)
        )

    @property
    def display_essay_question_numbers(self) -> tuple[int, ...]:
        """Print labels only; resolved numbers remain the scanning/grading contract."""
        if self.essay_numbering == "separate":
            return tuple(range(1, self.essay_count + 1))
        return tuple(n + self.label_offset for n in self.resolved_essay_question_numbers)

    @property
    def can_include_optional_essay_area(self) -> bool:
        return (
            self.essay_count <= 0
            and 0 < self.mc_count <= MAX_MC_WITH_OPTIONAL_ESSAY_AREA
        )

    @property
    def has_decorative_essay_area(self) -> bool:
        return (
            self.essay_count <= 0
            and self.mc_count > 0
            and self.render_essay_count > 0
        )

    @property
    def essay_instruction(self) -> str:
        if self.essay_score_questions:
            return "서술형은 작성칸에 적고 배점 칸은 비워 두세요."
        if self.essay_score_marks:
            return "서술형은 작성칸에 적고, 아래 교사 채점란은 비워 두세요."
        return "서술형 답안은 해당 번호의 작성칸에 깔끔하게 적어주세요."

    @property
    def essay_columns(self) -> tuple[tuple[int, ...], ...]:
        if not self.render_essay_count:
            return ()
        numbers = (
            self.display_essay_question_numbers if self.essay_count
            else tuple(range(1, self.render_essay_count + 1))
        )
        if self.essay_score_questions:
            return tuple(numbers[indices.start:indices.stop] for indices in essay_score_column_ranges(len(numbers)))
        return (numbers,)

    @property
    def render_essay_label(self) -> str:
        if self.has_decorative_essay_area:
            return "서술형 작성 공간"
        if self.render_essay_count > 0:
            return f"서술형 {self.render_essay_count}문항"
        return "서술형 답안"

    def validate(self) -> list[str]:
        """유효성 검사. 오류 메시지 리스트 반환 (빈 리스트면 유효)."""
        errors = []
        if not self.exam_title or not self.exam_title.strip():
            errors.append("시험명은 필수입니다.")
        if self.mc_count < 0 or self.mc_count > MAX_MC_QUESTIONS:
            errors.append(f"객관식 문항 수는 0~{MAX_MC_QUESTIONS} 사이여야 합니다.")
        if self.essay_count < 0 or self.essay_count > MAX_ESSAY_QUESTIONS:
            errors.append(f"서술형 문항 수는 0~{MAX_ESSAY_QUESTIONS} 사이여야 합니다.")
        if self.decorative_essay_count < 0 or self.decorative_essay_count > MAX_ESSAY_QUESTIONS:
            errors.append(
                f"표시용 서술형 문항 수는 0~{MAX_ESSAY_QUESTIONS} 사이여야 합니다."
            )
        if self.mc_count + self.essay_count < 1:
            errors.append("문항이 최소 1개 이상이어야 합니다.")
        if self.n_choices != 5:
            errors.append("보기 수는 5여야 합니다.")
        if self.essay_numbering not in {"continuous", "separate"}:
            errors.append("서술형 번호 방식은 continuous 또는 separate여야 합니다.")
        if self.choice_question_numbers and len(self.choice_question_numbers) != self.mc_count:
            errors.append("객관식 문항 번호 수가 객관식 문항 수와 일치해야 합니다.")
        if self.essay_question_numbers and len(self.essay_question_numbers) != self.essay_count:
            errors.append("서술형 문항 번호 수가 서술형 문항 수와 일치해야 합니다.")
        explicit_numbers = self.resolved_choice_question_numbers + self.resolved_essay_question_numbers
        if len(explicit_numbers) != len(set(explicit_numbers)) or any(n <= 0 for n in explicit_numbers):
            errors.append("문항 번호는 중복 없는 양의 정수여야 합니다.")
        elif set(explicit_numbers) != set(range(1, self.mc_count + self.essay_count + 1)):
            errors.append("문항 번호는 1번부터 전체 문항 수까지 빠짐없이 있어야 합니다.")
        if (
            0 <= self.mc_count <= MAX_MC_QUESTIONS
            and 0 <= self.render_essay_count <= MAX_ESSAY_QUESTIONS
        ):
            errors.extend(validate_layout(self.mc_count, self.render_essay_count))
        return errors

    def to_defaults_dict(self) -> dict:
        """프론트엔드 defaults 응답용."""
        return {
            "exam_title": self.exam_title,
            "lecture_name": self.lecture_name,
            "session_name": self.session_name,
            "mc_count": self.mc_count,
            "essay_count": self.essay_count,
            "essay_numbering": self.essay_numbering,
            "essay_score_marks": bool(self.essay_score_marks or self.essay_score_questions),
            "print_by_default": self.print_essay_score_grid_by_default,
            "auto_apply_supported": True,
            "partial_apply_supported": True,
            "include_optional_essay_area": self.include_optional_essay_area,
            "can_include_optional_essay_area": self.can_include_optional_essay_area,
            "render_essay_count": self.render_essay_count,
            "render_essay_label": self.render_essay_label,
            "n_choices": self.n_choices,
            "question_types": [
                "choice" if number in set(self.resolved_choice_question_numbers) else "essay"
                for number in range(1, self.mc_count + self.essay_count + 1)
            ],
            "choice_question_numbers": list(self.resolved_choice_question_numbers),
            "essay_question_numbers": list(self.resolved_essay_question_numbers),
            "logo_url": self.logo_url,
        }
