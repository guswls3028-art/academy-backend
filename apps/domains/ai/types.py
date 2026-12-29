from __future__ import annotations

from typing import Any, Dict, Literal, Optional, TypedDict


AIJobType = Literal[
    "ocr",
    "question_segmentation",
    "handwriting_analysis",
    "embedding",
    "problem_generation",
    "homework_video_analysis",
    "omr_grading",
    "excel_parsing",
    "attendance_excel_export",
    "staff_excel_export",
    "ppt_generation",
    "wrong_note_pdf_generation",
    "public_resource_reader",
    "school_report_photo_ocr",
    "problem_studio_package",
    "problem_studio_transfer",
    "problem_studio_transcription",
    "problem_review_analysis",
    "problem_review_export",
    "teacher_problem_explanation",
    "teacher_draft",
    "matchup_analysis",
    "matchup_index_exam",
    "matchup_search_qna",
    "matchup_manual_index",
    "matchup_public_cleanup",
]


class OCRPayload(TypedDict, total=False):
    image_path: str
    engine: Optional[Literal["google", "tesseract", "auto"]]
    academy_id: Optional[int]


class SegmentationPayload(TypedDict, total=False):
    image_path: str
    engine: Optional[Literal["yolo", "opencv", "template", "auto"]]


class HandwritingPayload(TypedDict, total=False):
    image_path: str


class EmbeddingPayload(TypedDict, total=False):
    texts: list[str]
    backend: Optional[Literal["local", "openai", "auto"]]


class ProblemGenerationPayload(TypedDict, total=False):
    ocr_text: str
    model: Optional[str]


class ProblemStudioPackagePayload(TypedDict, total=False):
    problem_studio_payload: Dict[str, Any]
    source_files: list[Dict[str, Any]]


class HomeworkVideoPayload(TypedDict, total=False):
    video_path: str
    frame_stride: Optional[int]
    min_frame_count: Optional[int]


def ensure_payload_dict(payload: Any) -> Dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    raise TypeError("payload must be a dict")
