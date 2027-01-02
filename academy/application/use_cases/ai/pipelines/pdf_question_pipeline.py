# apps/worker/ai_worker/ai/pipelines/pdf_question_pipeline.py
"""
PDF 시험지 문항 분할 + 해설 인식·매칭 파이프라인.

처리 흐름:
  1. PDF → 페이지별 이미지 변환 (이미지 파일이면 단일 페이지 취급)
  2. 각 페이지에서 문항 영역 세그멘테이션 (OpenCV/YOLO)
  3. PDF 텍스트 블록 추출 (PyMuPDF) — 문항 번호·해설 마커 감지
  4. 문항-해설 매칭 (번호 기반)
  5. 결과 반환: { questions: [...], explanations: [...], boxes: [...] }

데이터 계약:
  - questions: [{ number, bbox, page_index, text? }]
  - explanations: [{ question_number, text, page_index }]
  - boxes: [[x,y,w,h], ...] (하위 호환)
"""
from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from contextlib import ExitStack
from hashlib import sha256
from typing import Any, Callable, Dict, List, Optional, Tuple

from apps.infrastructure.storage.image_uploads import image_upload_batch
from apps.shared.contracts.ai_job import AIJob
from apps.shared.contracts.ai_result import AIResult
from academy.application.use_cases.ai.pipelines.exam_image_storage import upload_exam_png
from academy.adapters.ai.detection.segment_dispatcher import (
    register_pdf_seg_tmp_dirs,
    segment_questions_multipage,
)

logger = logging.getLogger(__name__)
PDF_QUESTION_STEPS = 5

# 문항 번호 패턴: "1.", "1)", "01.", "1 .", "문1.", "Q1." 등
_QUESTION_NUM_RE = re.compile(
    r"^[\s]*(?:문\s*)?(?:Q\.?\s*)?(\d{1,3})\s*[.).\s]",
    re.MULTILINE,
)

# 해설 섹션 마커 패턴
_EXPLANATION_MARKERS = re.compile(
    r"(?:^|\n)\s*(?:해설|풀이|정답\s*(?:및\s*)?해설|답\s*(?:및\s*)?풀이|explanation|answer\s*key)\s*",
    re.IGNORECASE | re.MULTILINE,
)

# 개별 해설 번호 패턴: "1.", "1)", "[1]" 등
_EXPLANATION_NUM_RE = re.compile(
    r"^[\s]*(?:해설\s*)?(\d{1,3})\s*[.):\]\s]",
    re.MULTILINE,
)

# 문항 뒤에 붙은 교사용 정답·해설 묶음의 시작. 일반 문제 본문에 등장할 수
# 있는 단독 "풀이"보다 의도가 명확한 결합 표지만 문항 제외 경계로 사용한다.
_SOLUTION_TAIL_MARKER = re.compile(
    r"^[ \t]*정[ \t]*답[ \t]*(?:및|과|&)[ \t]*(?:해[ \t]*설|풀[ \t]*이)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

_SUPPORT_ENTRY_RE = re.compile(
    r"(?:^|(?<=\s))(\d{1,3})\s*[.):/]\s*(.*?)"
    r"(?=(?:\s+\d{1,3}\s*[.):/]\s*)|\Z)",
    re.MULTILINE | re.DOTALL,
)
_CIRCLED_ANSWER_TRANSLATION = str.maketrans(
    {character: str(index) for index, character in enumerate("①②③④⑤⑥⑦⑧⑨", 1)}
)

_CHOICE_KEY_HEADING = re.compile(
    r"^[ \t]*(?:빠른[ \t]*정답표?|정답(?:표|[ \t]*및[ \t]*해설)?)"
    r"(?:[ \t]*\([^\n()]{1,30}\))?[ \t]*$", re.MULTILINE
)
_LABELLED_CHOICE = re.compile(
    r"^[ \t]*(\d{1,3})[.)][ \t]*\[(?:정답|답)\][ \t]*([①-⑨1-9])[ \t]*$",
    re.MULTILINE,
)
_PLAIN_QUESTION = re.compile(
    r"^[ \t]*(\d{1,3})[.)][ \t]*(?!\[(?:정답|답)\])\S", re.MULTILINE,
)
_CHOICE_TABLE = re.compile(
    r"(?:^|\n)번호([0-9 \t\r\n]+)\n정답([①-⑨ \t\r\n]+)"
)


@image_upload_batch()
def run_pdf_question_pipeline(
    *,
    job: AIJob,
    local_path: str,
    payload: Dict[str, Any],
    tenant_id: Optional[str],
    record_progress: Callable,
) -> AIResult:
    """
    PDF 문항 분할 + 해설 인식 통합 파이프라인.

    seg_result의 tmp_dirs는 dispatcher의 finally가 정리(register_pdf_seg_tmp_dirs).
    """
    total_steps = PDF_QUESTION_STEPS
    source_role = str(payload.get("source_role") or "problem").strip().lower()
    is_support = source_role in {"answer", "explanation"}

    if not is_support:
        # Step 1: 파일 분석 (PDF/이미지 감지)
        record_progress(
            job.id, "analyzing", 15,
            step_index=1, step_total=total_steps,
            step_name_display="파일 분석", step_percent=0,
            tenant_id=tenant_id,
        )

    from academy.application.use_cases.ai.pipelines.numbered_pdf_pipeline import numbered_pdf_result

    def progress(stage, percent, step, name):
        record_progress(job.id, stage, percent, step_index=step, step_total=total_steps,
                        step_name_display=name, step_percent=100, tenant_id=tenant_id)

    numbered = numbered_pdf_result(
        local_path, source_role, tenant_id, payload.get("exam_id"), job.id, progress,
        workbook=payload.get("jsw_workbook") is True,
    )
    if numbered is not None:
        return AIResult.done(job.id, numbered)

    # PDF/이미지 판별 + 페이지 이미지 렌더링 (크롭에 필요)
    seg_result = segment_questions_multipage(
        local_path,
        prefer_exam_raster=source_role == "problem",
        exam_pdf=source_role in {"problem", "explanation"},
    )
    register_pdf_seg_tmp_dirs(seg_result.get("tmp_dirs") or [])
    is_pdf = seg_result["is_pdf"]
    pages = seg_result["pages"]  # [{page_index, image_path, boxes}, ...]

    if not is_support:
        record_progress(
            job.id, "analyzing", 20,
            step_index=1, step_total=total_steps,
            step_name_display="파일 분석", step_percent=100,
            tenant_id=tenant_id,
        )

        # Step 2: 텍스트 추출 + 텍스트 기반 문항 분할 (PDF만)
        record_progress(
            job.id, "segmenting", 35,
            step_index=2, step_total=total_steps,
            step_name_display="문항 분할", step_percent=0,
            tenant_id=tenant_id,
        )

    text_blocks_by_page: Dict[int, List[Dict]] = {}
    full_text_by_page: Dict[int, str] = {}
    solution_tail_start: Optional[int] = None
    mixed_key_pages: set[int] = set()
    excluded_pages: set[int] = set()
    embedded_answers: List[Dict] = []

    if is_pdf:
        text_blocks_by_page, full_text_by_page = _extract_pdf_text(local_path)

        # dispatcher가 이미 text/OCR/OpenCV 우선순위, cross-page 검증과
        # product-facing display bbox를 적용했다. 여기서 question_splitter를
        # 다시 호출하면 그래프 확장·품질 보정이 사라지므로 그 결과를 문항의
        # 단일 정본으로 사용한다.
        ocr_page_texts = _extract_ocr_page_texts(
            [p for p in pages if not p.get("has_embedded_text")]
        )
        for page_idx, page_text in ocr_page_texts.items():
            if not full_text_by_page.get(page_idx):
                full_text_by_page[page_idx] = page_text

    if is_support:
        if not is_pdf:
            full_text_by_page.update(_extract_ocr_page_texts(pages))
        entries = _extract_numbered_support_entries(
            full_text_by_page,
            source_role=source_role,
        )
        ocr_augmented = False
        if is_pdf:
            # A scanned support PDF can still expose a small embedded header or
            # watermark. The general PDF pass then marks that page as text-backed,
            # although the numbered answers/explanations remain pixels. OCR those
            # hybrid pages and merge only new numbered facts, keeping native PDF
            # text authoritative when both paths recognize the same number.
            hybrid_page_texts = _extract_ocr_page_texts(
                [p for p in pages if p.get("has_embedded_text")]
            )
            ocr_entries = _extract_numbered_support_entries(
                hybrid_page_texts,
                source_role=source_role,
            )
            # A second occurrence on another page can be a different section.
            # Only collapse the two readings of the *same* source page.
            native_entries = {(entry["page_index"], entry["question_number"]) for entry in entries}
            for entry in ocr_entries:
                if (entry["page_index"], entry["question_number"]) in native_entries:
                    continue
                entries.append(entry)
                ocr_augmented = True
            entries.sort(
                key=lambda entry: (
                    int(entry.get("page_index") or 0),
                    int(entry["question_number"]),
                )
            )
        _attach_preserved_support_pages(
            entries=entries,
            pages=pages,
            tenant_id=tenant_id,
            exam_id=payload.get("exam_id"),
            job_id=job.id,
            source_role=source_role,
        )
        if source_role == "explanation" and is_pdf:
            crops = _crop_and_upload_explanation_images(
                explanations=entries, pages=pages, tenant_id=tenant_id,
                exam_id=payload.get("exam_id"), job_id=job.id, paired=True,
            )
            for entry in entries:
                key = crops.get(entry["question_number"])
                if key and entry.get("image_key"):
                    entry["source_attachment_image_key"] = entry["image_key"]
                    entry["image_key"] = key
                    entry["source_render_mode"] = "source_region_preserved"
        result = {
            "exam_id": payload.get("exam_id"),
            "source_role": source_role,
            "page_count": len(pages),
            "source_entry_count": len(entries),
            "recognition_status": "recognized" if entries else "unrecognized",
            "ocr_augmented": ocr_augmented,
            "source_issues": ([] if entries else [f"{source_role}_entries_not_recognized"]),
        }
        if source_role == "answer":
            result["answers"] = entries
        else:
            result["explanations"] = entries
        return AIResult.done(job.id, result)

    # 문제지는 빈 결과도 다시 만들지 않는다.
    if is_pdf:
        excluded_pages = _find_academy_review_cover_pages(
            full_text_by_page,
            pages,
        )
        key_pages, embedded_answers = _find_embedded_choice_key(full_text_by_page, pages)
        excluded_pages.update(key_pages)
        mixed_key_pages = {a["page_index"] for a in embedded_answers} - key_pages
        if not embedded_answers:
            solution_tail_start = _find_solution_tail_start(full_text_by_page, pages)
        if solution_tail_start is not None:
            excluded_pages.update(
                {
                    p["page_index"]
                    for p in pages
                    if p["page_index"] >= solution_tail_start
                }
            )

    problem_pages = [
        _without_key_rows(p, full_text_by_page[p["page_index"]])
        if p["page_index"] in mixed_key_pages else p
        for p in pages
    ]
    questions = _build_question_list(
        problem_pages,
        text_blocks_by_page,
        excluded_page_indexes=excluded_pages,
    )
    if is_pdf:
        _recover_missing_first_question_from_native_anchors(
            questions,
            text_blocks_by_page,
        )
        logger.info(
            "PDF_SEGMENTATION_RESULT_USED | job_id=%s | questions=%d | "
            "solution_tail_start=%s",
            job.id,
            len(questions),
            solution_tail_start,
        )

    total_boxes = len(questions)

    record_progress(
        job.id, "segmenting", 50,
        step_index=2, step_total=total_steps,
        step_name_display="문항 분할", step_percent=100,
        tenant_id=tenant_id,
    )

    logger.info(
        "PDF_QUESTION_PIPELINE | job_id=%s | pages=%d | questions=%d | is_pdf=%s",
        job.id, len(pages), total_boxes, is_pdf,
    )

    # Step 3: 해설 추출
    record_progress(
        job.id, "extracting_text", 65,
        step_index=3, step_total=total_steps,
        step_name_display="해설 추출", step_percent=0,
        tenant_id=tenant_id,
    )

    question_numbers = {_printed_number(q) for q in questions}
    explanations = []
    if embedded_answers:
        checked, surplus_key_numbers, ambiguous_key_numbers = _screen_embedded_choices(
            questions, embedded_answers, full_text_by_page, mixed_key_pages,
        )
        trusted = {(a["page_index"], a["question_number"]) for a in checked}
        explanations = [
            item for item in _extract_labelled_choice_explanations(text_blocks_by_page, embedded_answers)
            if item["text"] and (item["page_index"], item["question_number"]) in trusted
        ]
    elif is_pdf:
        explanations = _extract_explanations(
            full_text_by_page, solution_tail_start=solution_tail_start,
        )

    record_progress(
        job.id, "extracting_text", 75,
        step_index=3, step_total=total_steps,
        step_name_display="해설 추출", step_percent=100,
        tenant_id=tenant_id,
    )

    # Step 4: 문항·해설 매칭 (이미 번호 기반으로 완료)
    record_progress(
        job.id, "matching", 85,
        step_index=4, step_total=total_steps,
        step_name_display="문항·해설 매칭", step_percent=100,
        tenant_id=tenant_id,
    )

    # Step 5: 문항 이미지 크롭 + R2 업로드
    record_progress(
        job.id, "cropping", 90,
        step_index=5, step_total=total_steps,
        step_name_display="문항 이미지 저장", step_percent=0,
        tenant_id=tenant_id,
    )

    exam_id = payload.get("exam_id")
    question_image_keys, explanation_image_keys = _store_exam_crops(
        questions=questions, explanations=explanations, pages=pages, is_pdf=is_pdf,
        tenant_id=tenant_id, exam_id=exam_id, job_id=job.id,
    )
    for explanation in explanations:
        number = explanation.get("question_number")
        if number in explanation_image_keys:
            explanation["image_key"] = explanation_image_keys[number]
            explanation["match_confidence"] = 1.0

    # 하위 호환: boxes 필드 유지 (flat list)
    flat_boxes = [question["bbox"] for question in questions]
    if tenant_id and exam_id:
        for question in questions:
            if question["number"] not in question_image_keys:
                question.pop("shared_passage_v1", None)
                question["quality_flags"] = sorted(set(question.get("quality_flags", [])) | {"image_missing"})

    # 실제 분리된 문항과 번호가 일치하는 해설만 결과에 포함한다. 번호가
    # 있어도 해당 문항이 없으면 callback의 FK/조회 경계로 넘기지 않는다.
    matched_explanations = [
        explanation
        for explanation in explanations
        if explanation.get("question_number") in question_numbers
    ]
    unmatched_count = len(explanations) - len(matched_explanations)
    if unmatched_count > 0:
        logger.warning(
            "PDF_QUESTION_PIPELINE_UNMATCHED_EXPLANATIONS | job_id=%s | unmatched=%d",
            job.id, unmatched_count,
        )

    # 세그멘테이션 방식 분류 — 사용자 UI 피드백 + 운영 관측용
    segmentation_method = _classify_segmentation_method(
        is_pdf=is_pdf,
        pages=pages,
        questions=questions,
    )

    result = {
        "boxes": flat_boxes,
        "questions": [
            {
                "number": q["number"],
                "bbox": list(q["bbox"]),
                "page_index": q["page_index"],
                "text": q.get("text"),
                **({"quality_flags": q["quality_flags"]} if q.get("quality_flags") else {}),
                **({"shared_passage_v1": q["shared_passage_v1"]} if q.get("shared_passage_v1") else {}),
                "original_number": _printed_number(q),
            }
            for q in questions
        ],
        "explanations": matched_explanations,
        "question_image_keys": question_image_keys,
        "page_count": len(pages),
        "total_questions": len(questions),
        "is_pdf": is_pdf,
        "exam_id": payload.get("exam_id"),
        "segmentation_method": segmentation_method,
    }
    if unmatched_count:
        result["unmatched_teacher_explanation_numbers"] = sorted({
            int(item["question_number"]) for item in explanations
            if item.get("question_number") and item["question_number"] not in question_numbers
        })
    if embedded_answers:
        result["answer_source_mode"] = "embedded_numbered_key"
        result["answers"] = checked
        result["unmatched_answer_numbers"] = sorted(surplus_key_numbers)
        result["ambiguous_question_numbers"] = sorted(ambiguous_key_numbers)

    logger.info(
        "PDF_QUESTION_PIPELINE_DONE | job_id=%s | questions=%d | explanations=%d (unmatched=%d)",
        job.id, len(questions), len(matched_explanations), unmatched_count,
    )

    return AIResult.done(job.id, result)


def _classify_segmentation_method(
    *,
    is_pdf: bool,
    pages: List[Dict],
    questions: List[Dict],
) -> str:
    """
    사용된 세그멘테이션 방식을 분류해서 meta로 노출.

    Returns:
        "text"  — PDF text blocks 기반 분할 (모든 페이지 text)
        "ocr"   — OCR 기반 분할 (스캔본 포함)
        "mixed" — 일부 text, 일부 OCR (하이브리드 PDF)
        "opencv"— OpenCV fallback만 사용 (OCR 크레덴셜 없음/실패)
        "image" — 단일 이미지 입력
    """
    if not is_pdf:
        return "image"

    if not questions:
        return "opencv"  # 아무것도 못 찾음 → _build_question_list 폴백 사용

    # 페이지별 텍스트 유무 기준
    has_text_pages = sum(1 for p in pages if p.get("has_embedded_text"))
    scan_pages = len(pages) - has_text_pages

    if has_text_pages == len(pages):
        return "text"
    if has_text_pages == 0:
        return "ocr"
    return "mixed"


def _find_solution_tail_start(
    full_text_by_page: Dict[int, str],
    pages: List[Dict],
) -> Optional[int]:
    """Return the first trailing teacher answer/solution page, if present.

    A marker is trusted only after at least one earlier page produced a problem
    box. This avoids treating a cover or table of contents that merely mentions
    answer material as the start of the document's problem-free tail.
    """
    question_page_indexes = {
        int(page.get("page_index", 0))
        for page in pages
        if page.get("boxes")
    }
    for page_idx in sorted(full_text_by_page):
        page_text = full_text_by_page.get(page_idx) or ""
        if not _SOLUTION_TAIL_MARKER.search(page_text):
            continue
        if not any(previous < page_idx for previous in question_page_indexes):
            continue
        logger.info("PDF_SOLUTION_TAIL_FOUND | page=%d", page_idx)
        return page_idx
    return None


def _choice_table_rows(page_text: str):
    for numbers, choices in _CHOICE_TABLE.findall(page_text):
        labels = numbers.split()
        values = re.findall(r"[①-⑨]", choices)
        if len(labels) != len(values) or any(len(label) > 3 for label in labels):
            continue
        for label, choice in zip(labels, values):
            yield int(label), choice.translate(_CIRCLED_ANSWER_TRANSLATION)


def _check_choice_summary(entries: List[Dict], page_text: str) -> List[Dict]:
    """Leave conflicting printed answers for the teacher to resolve in review."""
    summary: dict[int, set[str]] = {}
    for number, answer in _choice_table_rows(page_text):
        summary.setdefault(number, set()).add(answer)
    return [
        entry for entry in entries
        if entry["question_number"] not in summary or summary[entry["question_number"]] == {entry["answer"]}
    ]


def _printed_number(question: Dict) -> int:
    return int((question.get("meta") or {}).get("original_number") or question["number"])


def _screen_embedded_choices(questions, entries, texts, mixed_pages):
    """Compare each key only with the body immediately before it."""
    bodies = defaultdict(set)
    keys = defaultdict(list)
    for question in questions:
        bodies[question["page_index"]].add(_printed_number(question))
    for entry in entries:
        keys[entry["page_index"]].append(entry)

    sections = []
    for page in sorted(bodies.keys() | keys.keys()):
        if not sections or (page in bodies and sections[-1][1]):
            sections.append((set(), []))
        body, key = sections[-1]
        body.update(bodies.get(page, ()))
        key.extend(keys.get(page, ()))

    ambiguous = {a["question_number"] for a in entries if a["page_index"] in mixed_pages}
    extras = set()
    checked = []
    for body, key in sections:
        # A summary table followed by numbered explanations is one source.
        # Compare the values even if the two formats fall on different pages.
        key_pages = sorted({a["page_index"] for a in key})
        labelled_pages = {p for p in key_pages if _LABELLED_CHOICE.search(texts[p])}
        labelled = {a["question_number"] for a in key if a["page_index"] in labelled_pages}
        candidates = [
            a for a in key
            if a["page_index"] in labelled_pages or a["question_number"] not in labelled
        ]
        counts = Counter(a["question_number"] for a in candidates)
        ambiguous.update(n for n, count in counts.items() if count > 1)
        numbers = set(counts)
        extras.update(numbers - body)
        if body < numbers:
            # A strict superset may be a different edition. Keep the existing
            # manual review policy instead of pre-filling the smaller paper.
            continue
        eligible = body - ambiguous
        trusted = [a for a in candidates if a["question_number"] in eligible]
        summary = "\n".join(texts[p] for p in key_pages)
        valid = _check_choice_summary(trusted, summary)
        ambiguous.update({a["question_number"] for a in trusted} - {a["question_number"] for a in valid})
        checked.extend(valid)
    return checked, extras, ambiguous


def _find_embedded_choice_key(
    texts: Dict[int, str], pages: List[Dict],
) -> Tuple[set[int], List[Dict]]:
    """Identify key pages independently of whether their answers can be paired."""
    first_problem = min(
        (p["page_index"] for p in pages if p.get("boxes") or p.get("numbers")),
        default=None,
    )
    key_pages: set[int] = set()
    entries = []
    reading_key = False
    for idx, text in sorted(texts.items()):
        if first_problem is None or idx <= first_problem:
            continue
        if not reading_key and not _CHOICE_KEY_HEADING.search(text):
            continue
        labels = [
            (int(m[1]), m[2].translate(_CIRCLED_ANSWER_TRANSLATION))
            for m in _LABELLED_CHOICE.finditer(text)
        ]
        if not labels and not _PLAIN_QUESTION.search(text):
            labels = list(_choice_table_rows(text))
        # Page-local exclusion keeps a subsequent paper, even with a repeated
        # numbering sequence. A mixed page is not safe to discard wholesale.
        if not labels:
            reading_key = False
            continue
        reading_key = not _PLAIN_QUESTION.search(text)
        if reading_key:
            key_pages.add(idx)
        for number, answer in labels:
            entries.append({
                "question_number": number,
                "answer": answer,
                "page_index": idx,
                "source": "source_file",
            })
    return key_pages, entries


def _without_key_rows(page: Dict, text: str) -> Dict:
    """Retain real questions on a mixed page; never delete a box by position alone."""
    answers = [(m.start(), int(m[1]), False) for m in _LABELLED_CHOICE.finditer(text)]
    questions = [(m.start(), int(m[1]), True) for m in _PLAIN_QUESTION.finditer(text)]
    anchors = sorted(answers + questions)
    numbers = page.get("numbers") or []
    if not numbers or len(numbers) != len(page["boxes"]):
        return page
    if numbers == [n for _, n, _ in anchors]:
        keep = [i for i, (_, _, is_question) in enumerate(anchors) if is_question]
    else:
        only_answers = {n for _, n, _ in answers} - {n for _, n, _ in questions}
        keep = [i for i, n in enumerate(numbers) if n not in only_answers]
    return {
        **page,
        **{
            name: [page[name][i] for i in keep]
            for name in ("boxes", "numbers", "quality_flags", "bbox_meta", "related_crops", "shared_passages")
            if len(page.get(name) or []) == len(numbers)
        },
    }


def _extract_labelled_choice_explanations(
    blocks: Dict[int, List[Dict]], answers: List[Dict],
) -> List[Dict]:
    entries: List[Dict] = []
    for idx in sorted({answer["page_index"] for answer in answers}):
        # Keep teacher text across page breaks, stripping only the printed
        # grade/subject masthead. The folio alternates sides on facing pages.
        text = "\n".join(
            block["text"] for block in blocks.get(idx, [])
            if not (
                re.search(r"(?:고\s*[1-3]|[1-3]\s*학년)", block["text"])
                and re.search(r"영\s*역", block["text"])
                and len(block["text"]) < 70
                and not _LABELLED_CHOICE.search(block["text"])
            )
        )
        matches = list(_LABELLED_CHOICE.finditer(text))
        if not matches:
            continue
        # The preceding solution may continue across a physical page break.
        if entries and entries[-1]["page_index"] == idx - 1 and not _CHOICE_KEY_HEADING.search(text):
            # A repeated standalone page title is not part of the previous answer.
            prefix = re.sub(
                r"\A\s*선생님[ \t]+풀이[ \t]*(?=\r?\n|\Z)", "", text[:matches[0].start()],
            )
            if prefix.strip():
                entries[-1]["text"] = (entries[-1]["text"] + "\n" + prefix.strip())[:2000]
                entries[-1]["continues_on_next_page"] = True
        for i, match in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            entries.append({
                "question_number": int(match[1]),
                "text": text[match.end():end].strip()[:2000],
                "page_index": idx,
            })
    return entries


def _find_academy_review_cover_pages(
    full_text_by_page: Dict[int, str],
    pages: List[Dict],
) -> set[int]:
    """Find short dated academy review covers without changing split routing.

    The range label on these covers (for example ``1. 평면좌표``) is useful to
    the dispatcher's document-level workbook detection, but it is not a saved
    question. Filtering after segmentation preserves that routing signal while
    keeping the cover out of exam questions and legacy boxes.
    """
    pages_with_boxes = {
        int(page.get("page_index", 0))
        for page in pages
        if page.get("boxes")
    }
    cover_pages: set[int] = set()
    for page_idx, page_text in full_text_by_page.items():
        if page_idx not in pages_with_boxes or len(page_text) > 240:
            continue
        if not re.search(
            r"\d{1,2}\s*/\s*\d{1,2}\s*\([월화수목금토일]\)",
            page_text,
        ):
            continue
        if not re.search(r"\bHyper\b", page_text, re.IGNORECASE):
            continue
        if not re.search(
            r"(?:Routine|Remake).*복습\s*Test",
            page_text,
            re.IGNORECASE | re.DOTALL,
        ):
            continue
        cover_pages.add(page_idx)
        logger.info("PDF_ACADEMY_REVIEW_COVER_FOUND | page=%d", page_idx)
    return cover_pages


def _resolve_number_conflicts(questions: List[Dict], *, source: str) -> None:
    """
    번호 중복을 in-place로 해결.

    페이지 순서(page_index, bbox.y) 기준으로 먼저 등장한 번호는 유지,
    뒤에 등장한 중복 번호만 다음 가용 번호로 재할당.

    기존의 "모든 번호 sequential 재할당"은 파괴적이어서 실제 번호 정보를 소실 →
    surgical dedup으로 교체.
    """
    if len(questions) <= 1:
        return

    before = [q["number"] for q in questions]
    if len(set(before)) == len(before):
        return  # 중복 없음

    # 페이지 순서로 정렬 (안전장치 — 호출자가 정렬했어도 보장)
    questions.sort(key=lambda q: (q.get("page_index", 0), q.get("bbox", [0, 0])[1]))

    max_num = max(before)
    seen: set[int] = set()
    next_free = max_num + 1
    changes: List[Tuple[int, int]] = []

    for q in questions:
        num = q["number"]
        if num not in seen:
            seen.add(num)
            # original_number 기록 (충돌 없던 경우에도 일관성 위해)
            q.setdefault("meta", {})["original_number"] = num
            continue
        # 중복 발견 — 다음 가용 번호 할당, 원본 번호는 meta에 보존
        while next_free in seen:
            next_free += 1
        q.setdefault("meta", {})["original_number"] = num
        changes.append((num, next_free))
        q["number"] = next_free
        seen.add(next_free)
        next_free += 1

    if changes:
        logger.warning(
            "%s_DEDUP | conflicts_resolved=%d | changes=%s",
            source, len(changes), changes[:10],
        )


def _extract_ocr_page_texts(pages: List[Dict]) -> Dict[int, str]:
    """Return OCR text needed for explanation parsing on scan-only pages.

    Question boxes and numbers already come from ``segment_questions_multipage``;
    this helper intentionally does not create a second segmentation result.
    """
    if not pages:
        return {}

    try:
        from academy.adapters.ai.detection.segment_ocr import is_ocr_available
        from academy.adapters.ai.ocr.google import google_ocr_blocks
    except ImportError as e:
        logger.warning("OCR_TEXT_IMPORT_FAIL | %s", e)
        return {}

    if not is_ocr_available():
        logger.info("OCR_TEXT_SKIP | reason=no_credentials")
        return {}

    page_texts: Dict[int, str] = {}

    for page in pages:
        image_path = page.get("image_path")
        page_idx = page.get("page_index", 0)
        if not image_path:
            continue

        try:
            blocks = google_ocr_blocks(image_path)
            if blocks:
                sorted_blocks = sorted(blocks, key=lambda b: (b.y0, b.x0))
                page_texts[page_idx] = "\n".join(b.text for b in sorted_blocks)
        except Exception as e:
            logger.warning(
                "OCR_TEXT_PAGE_FAIL | page=%d | error=%s",
                page_idx, e,
            )

    return page_texts


def _extract_numbered_support_entries(
    full_text_by_page: Dict[int, str],
    *,
    source_role: str,
) -> List[Dict]:
    """Extract numbered source facts without generating or rewriting content."""
    entries: List[Dict] = []
    for page_idx in sorted(full_text_by_page):
        page_text = _normalize_support_entry_markers(
            str(full_text_by_page.get(page_idx) or "")
        )
        if source_role == "explanation":
            page_text = re.sub(
                r"(?im)^[ \t]*(?:(?:Q\.?|해설)[ \t]*(\d{1,3})[.):]|\[(\d{1,3})\]|\((\d{1,3})\))[ \t]*",
                lambda match: f"{match[1] or match[2] or match[3]}. ",
                page_text,
            )
        for match in _SUPPORT_ENTRY_RE.finditer(page_text):
            number = int(match.group(1))
            if number <= 0:
                continue
            source_text = " ".join(match.group(2).split()).strip()
            if not source_text:
                continue
            if source_role == "answer":
                answer = _extract_answer_value(source_text)
                if answer is None:
                    continue
                entry = {
                    "question_number": number,
                    "answer": answer,
                    "source_text": source_text[:500],
                    "page_index": int(page_idx),
                    "match_confidence": 1.0,
                    "source": "source_file",
                }
            else:
                entry = {
                    "question_number": number,
                    "text": source_text[:2000],
                    "page_index": int(page_idx),
                    "match_confidence": 1.0,
                    "source": "source_file",
                    "source_render_mode": "source_page_preserved",
                    "source_attachment_requires_review": True,
                }
            entries.append(entry)
    return entries


def _normalize_support_entry_markers(page_text: str) -> str:
    """Normalize only unambiguous line-leading source question markers."""
    normalized = re.sub(
        r"(?m)^(\s*\d{1,3})\s*번\s*(?:[.):/\-–—]\s*)?",
        r"\1. ",
        page_text,
    )
    return re.sub(
        r"(?m)^(\s*\d{1,3})\s+(?=\S)",
        r"\1. ",
        normalized,
    )


def _extract_answer_value(source_text: str) -> str | None:
    text = re.sub(r"^\s*(?:\[(?:정답|답)\]|정답|답)\s*[:：]?\s*", "", source_text).strip()
    if not text or re.match(r"^(?:해설\s*참조|풀이\s*참조)", text):
        return None
    # A dedicated answer source can contain symbolic short answers such as
    # ``x=2`` or ``√3/2``. Keep that teacher-authored value verbatim instead of
    # dropping it merely because it is not an OMR token. If an explanation is
    # present in the same numbered block, only use text before its explicit
    # marker; the preserved source page remains available for review.
    answer_text = re.split(
        r"\s+(?:해설|풀이)\s*[:：]?\s*",
        text,
        maxsplit=1,
    )[0].strip()
    if not answer_text:
        return None
    token_match = re.match(
        r"([①②③④⑤⑥⑦⑧⑨](?:\s*[,/&]\s*[①②③④⑤⑥⑦⑧⑨])*)"
        r"|([A-Ea-e](?:\s*[,/&]\s*[A-Ea-e])*)"
        r"|([+-]?\d{1,3}(?:\s*[,/&]\s*[+-]?\d{1,3})*)",
        answer_text,
    )
    if not token_match:
        return answer_text[:500]
    return re.sub(r"\s+", "", token_match.group(0)).translate(
        _CIRCLED_ANSWER_TRANSLATION
    ).upper()


def _attach_preserved_support_pages(
    *,
    entries: List[Dict],
    pages: List[Dict],
    tenant_id: Optional[str],
    exam_id: Optional[str],
    job_id: str,
    source_role: str,
) -> None:
    """Attach original rendered pages so handwriting, images and formulae survive OCR."""
    if not entries or not tenant_id or not exam_id:
        return
    try:
        import cv2

        from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage
    except Exception:
        return

    page_paths = {
        int(page.get("page_index") or 0): str(page.get("image_path") or "")
        for page in pages
    }
    keys: Dict[int, str] = {}
    for page_idx in {int(entry["page_index"]) for entry in entries}:
        page_path = page_paths.get(page_idx)
        if not page_path:
            continue
        image = cv2.imread(page_path)
        if image is None:
            continue
        encoded, buffer = cv2.imencode(".png", image)
        if not encoded:
            continue
        try:
            keys[page_idx] = upload_exam_png(
                upload_fileobj_to_r2_storage, tenant_id=tenant_id, exam_id=exam_id,
                category=f"{source_role}-sources", filename=f"page-{page_idx + 1:03d}.png",
                png=buffer.tobytes(),
            )
        except Exception:
            logger.warning(
                "SUPPORT_PAGE_UPLOAD_FAILED | job_id=%s | role=%s | page=%s",
                job_id,
                source_role,
                page_idx,
                exc_info=True,
            )
    for entry in entries:
        key = keys.get(int(entry["page_index"]))
        if not key:
            continue
        if source_role == "answer":
            entry["source_image_key"] = key
        else:
            entry["image_key"] = key


def _extract_pdf_text(
    pdf_path: str,
) -> Tuple[Dict[int, List[Dict]], Dict[int, str]]:
    """
    PDF에서 페이지별 텍스트 블록 추출.
    Returns: (text_blocks_by_page, full_text_by_page)
    """
    try:
        from academy.adapters.tools.pymupdf_renderer import PdfDocument

        blocks_by_page: Dict[int, List[Dict]] = {}
        text_by_page: Dict[int, str] = {}

        with PdfDocument(pdf_path) as doc:
            for i in range(doc.page_count()):
                raw_blocks = doc.extract_text_blocks(i)
                blocks = [
                    {
                        "text": b.text,
                        "x0": b.x0, "y0": b.y0,
                        "x1": b.x1, "y1": b.y1,
                    }
                    for b in raw_blocks
                ]
                blocks_by_page[i] = blocks
                text_by_page[i] = "\n".join(b.text for b in raw_blocks)

        return blocks_by_page, text_by_page

    except Exception as e:
        logger.warning("PDF_TEXT_EXTRACT_FAILED | error=%s", e)
        return {}, {}


def _build_question_list(
    pages: List[Dict],
    text_blocks_by_page: Dict[int, List[Dict]],
    *,
    excluded_page_indexes: Optional[set[int]] = None,
) -> List[Dict]:
    """
    공통 dispatcher가 확정한 박스와 번호로 문항 목록을 만든다.

    전략:
    1. dispatcher의 numbers를 우선 사용한다.
    2. 번호가 없는 OpenCV 박스만 텍스트 매칭 후 순차 번호를 사용한다.
    3. 정답·해설 꼬리 페이지는 문항 후보에서 제외한다.
    """
    questions = []
    global_number = 0
    excluded_page_indexes = excluded_page_indexes or set()

    for page in pages:
        page_idx = page["page_index"]
        if page_idx in excluded_page_indexes:
            logger.info("QUESTION_LIST_SKIP_SOLUTION_PAGE | page=%d", page_idx)
            continue
        boxes = page["boxes"]
        segmented_numbers = list(page.get("numbers") or [])
        passages = page.get("shared_passages") or []
        flags = page.get("quality_flags") or []
        text_blocks = text_blocks_by_page.get(page_idx, [])

        for box_index, bbox in enumerate(boxes):
            global_number += 1

            detected_number = (
                segmented_numbers[box_index]
                if box_index < len(segmented_numbers)
                else None
            )
            matched_text = None

            if detected_number is None and text_blocks:
                detected_number, matched_text = _match_text_to_bbox(
                    bbox, text_blocks,
                )

            number = int(detected_number or global_number)
            warnings = list(flags[box_index]) if box_index < len(flags) else []
            if not detected_number:
                warnings.append("number_unverified")
            questions.append({
                "number": number,
                "bbox": bbox,
                "page_index": page_idx,
                "text": matched_text,
                "meta": {"original_number": number},
                **({"_passage": passages[box_index]} if len(passages) == len(boxes) and passages[box_index] else {}),
                **({"quality_flags": warnings} if warnings else {}),
            })

    _resolve_number_conflicts(questions, source="SEGMENTATION_RESULT")

    return questions


def _recover_missing_first_question_from_native_anchors(
    questions: List[Dict],
    text_blocks_by_page: Dict[int, List[Dict]],
) -> None:
    """Recover a leading Q1 only when the native PDF evidence is unambiguous.

    A two-column Ymath page can contain both a section title beginning with
    ``1.`` and the real first question.  The dispatcher therefore stays
    conservative and may return Q2-Q4 while omitting Q1.  Native PDF anchors
    let us recover that one box safely when exact ``1.`` and ``2.`` text blocks
    are vertically aligned in the same column and Q2 already has a trusted
    dispatcher crop.  Other gaps remain teacher-review failures rather than
    guessed crops.
    """
    if not questions or any(int(question.get("number") or 0) == 1 for question in questions):
        return

    q2_candidates = [
        question
        for question in questions
        if int(question.get("number") or 0) == 2
    ]
    if len(q2_candidates) != 1:
        return
    q2 = q2_candidates[0]
    page_index = int(q2.get("page_index") or 0)
    same_page_questions = [
        question
        for question in questions
        if int(question.get("page_index") or 0) == page_index
    ]
    if len(same_page_questions) < 2:
        return

    anchors: dict[int, Dict] = {}
    for block in text_blocks_by_page.get(page_index, []):
        match = re.fullmatch(r"\s*([12])\s*\.\s*", str(block.get("text") or ""))
        if not match:
            continue
        number = int(match.group(1))
        if number in anchors:
            return
        anchors[number] = block
    if set(anchors) != {1, 2}:
        return

    first_anchor = anchors[1]
    second_anchor = anchors[2]
    first_x = float(first_anchor.get("x0") or 0.0)
    second_x = float(second_anchor.get("x0") or 0.0)
    first_y = float(first_anchor.get("y0") or 0.0)
    second_y = float(second_anchor.get("y0") or 0.0)
    same_column_tolerance = max(3.0, abs(second_x) * 0.15)
    if (
        second_y <= 0
        or first_y <= 0
        or first_y >= second_y * 0.85
        or abs(first_x - second_x) > same_column_tolerance
    ):
        return

    q2_bbox = tuple(q2.get("bbox") or ())
    if len(q2_bbox) != 4 or int(q2_bbox[1]) <= 0:
        return
    q2_x, q2_y, q2_width, _q2_height = (int(value) for value in q2_bbox)
    recovered_y = max(0, round(q2_y * first_y / second_y))
    recovered_height = q2_y - recovered_y
    if recovered_height <= 0:
        return

    recovered = {
        "number": 1,
        "bbox": (q2_x, recovered_y, q2_width, recovered_height),
        "page_index": page_index,
        "text": None,
        "meta": {
            "original_number": 1,
            "recovered_from_native_pdf_anchor": True,
        },
    }
    questions.insert(questions.index(q2), recovered)
    logger.info(
        "PDF_NATIVE_FIRST_QUESTION_RECOVERED | page=%d | bbox=%s",
        page_index,
        recovered["bbox"],
    )


def _match_text_to_bbox(
    bbox: Tuple[int, int, int, int],
    text_blocks: List[Dict],
) -> Tuple[Optional[int], Optional[str]]:
    """
    바운딩 박스와 겹치는 텍스트 블록에서 문항 번호 추출.
    """
    x, y, w, h = bbox
    bx0, by0, bx1, by1 = x, y, x + w, y + h

    best_text = None
    best_overlap = 0

    for block in text_blocks:
        tx0, ty0, tx1, ty1 = block["x0"], block["y0"], block["x1"], block["y1"]

        # 좌표계가 다를 수 있으므로 넉넉한 겹침 판정
        overlap_x = max(0, min(bx1, tx1) - max(bx0, tx0))
        overlap_y = max(0, min(by1, ty1) - max(by0, ty0))
        overlap = overlap_x * overlap_y

        if overlap > best_overlap:
            best_overlap = overlap
            best_text = block["text"]

    if best_text:
        match = _QUESTION_NUM_RE.search(best_text)
        if match:
            return int(match.group(1)), best_text

    return None, best_text


def _record_passage(q, *, pages_by_id, parts, origin, crop, png, tenant_id, exam_id, job_id):
    """Bind a verified page rectangle to this exact stored crop. No local paths leave the worker."""
    mark = q.get("_passage")
    if not mark or not job_id:
        return
    page, start, end, left, top, right, bottom, native = mark
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0 or not start <= _printed_number(q) <= end:
        return
    if native:
        x, y = origin
        if page != q["page_index"] or x != left or y > top or any(p["before"] for p in parts):
            return
        offset = top - y
    else:
        leading = [p for p in parts if p["before"]]
        if (len(leading) != 1 or leading[0]["source"] != pages_by_id.get(page)
                or tuple(leading[0]["bounds"]) != (left, top, right, bottom)):
            return
        offset = 0
    if width > crop.shape[1] or offset + height >= crop.shape[0]:
        return
    group = f"{tenant_id}/{exam_id}/{job_id}/{page}/{start}-{end}/{left},{top},{right},{bottom}"
    q["shared_passage_v1"] = {
        "group": sha256(group.encode()).hexdigest(), "png": sha256(png).hexdigest(),
        "offset": offset, "width": width, "height": height, "number": _printed_number(q),
    }


def _store_exam_crops(*, questions, explanations, pages, is_pdf, tenant_id, exam_id, job_id):
    """Render in order. Only encoded PNGs may overlap, and only confirmed keys leave this scope."""
    with ExitStack() as stack:
        submit = None
        failed = set()

        def enqueue(**kwargs):
            nonlocal submit, failed
            if submit is None:
                # No client for empty crops. Setup failures stay local to the
                # failed image and the next crop can try opening the batch.
                from apps.infrastructure.storage.exam_images import exam_png_uploads

                submit, failed = stack.enter_context(exam_png_uploads())
            submit(**kwargs)

        target = dict(pages=pages, tenant_id=tenant_id, exam_id=exam_id, job_id=job_id,
                      upload=enqueue if is_pdf else None)
        keys = _crop_and_upload_question_images(questions=questions, **target)
        solutions = _crop_and_upload_explanation_images(explanations=explanations, **target)

    if failed:
        keys = {number: key for number, key in keys.items() if key not in failed}
        solutions = {number: key for number, key in solutions.items() if key not in failed}
    logger.info("CROP_DONE | job_id=%s | uploaded=%d/%d", job_id, len(keys), len(questions))
    return keys, solutions


def _crop_and_upload_question_images(
    *,
    questions: List[Dict],
    pages: List[Dict],
    tenant_id: Optional[str],
    exam_id: Optional[str],
    job_id: str,
    upload: Optional[Callable] = None,
) -> Dict[int, str]:
    """
    각 문항의 bbox를 페이지 이미지에서 크롭하여 R2 Storage에 업로드.

    Returns:
        {question_number: r2_key, ...}
    """
    if not tenant_id or not exam_id:
        logger.warning(
            "CROP_SKIP_NO_IDS | job_id=%s | tenant_id=%s | exam_id=%s",
            job_id, tenant_id, exam_id,
        )
        return {}

    import cv2
    from academy.adapters.ai.detection.page_reader import page_reader

    pages_by_id = {page["page_index"]: page.get("image_path") for page in pages}
    allowed_paths = {path for path in pages_by_id.values() if path}
    if not allowed_paths:
        logger.warning("CROP_NO_PAGE_IMAGES | job_id=%s", job_id)
        return {}

    # Keep only the current sheet and a shared passage/continuation, local to this job.
    read_page = page_reader(allowed_paths=allowed_paths, capacity=2)

    from academy.adapters.ai.detection.exam_pdf_regions import trim_exam_box
    from academy.adapters.ai.detection.question_fragments import compose_crop

    native_pages = {p["page_index"] for p in pages if p.get("_exam_layout")}
    trimmed_passages = {}
    related = {
        (p["page_index"], tuple(box)): parts for p in pages
        for box, parts in zip(p.get("boxes", []), p.get("related_crops", [])) if parts
    }

    result_keys: Dict[int, str] = {}

    if upload is None:
        try:
            from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage as upload
        except Exception as e:
            logger.warning("CROP_R2_IMPORT_FAILED | job_id=%s | error=%s", job_id, e)
            return {}

    loaded_page = False
    for q in questions:
        q_num = q["number"]
        page_idx = q["page_index"]
        bbox = q["bbox"]

        img = read_page(pages_by_id.get(page_idx))
        if img is None:
            continue
        loaded_page = True

        x, y, w, h = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
        img_h, img_w = img.shape[:2]

        # bbox 경계 안전 처리
        x = max(0, x)
        y = max(0, y)
        x2 = min(img_w, x + w)
        y2 = min(img_h, y + h)

        if x2 <= x or y2 <= y:
            logger.warning(
                "CROP_INVALID_BBOX | job_id=%s | q=%d | bbox=%s | img_size=%sx%s",
                job_id, q_num, bbox, img_w, img_h,
            )
            continue

        # 크롭 + PNG 인코딩
        parts = related.get((page_idx, tuple(bbox))) or []
        if page_idx in native_pages:
            x, y, w, h = trim_exam_box(img, (x, y, x2 - x, y2 - y))
            x2, y2 = x + w, y + h
            q["bbox"] = (x, y, w, h)
        mark = q.get("_passage")
        if mark and not mark[-1]:
            source, start, end, left, top, right, bottom, _ = mark
            original = (left, top, right, bottom)
            if source in native_pages and mark not in trimmed_passages:
                source_img = read_page(pages_by_id.get(source))
                if source_img is not None:
                    a, b, c, d = trim_exam_box(source_img, (left, top, right - left, bottom - top))
                    trimmed_passages[mark] = (a, b, a + c, b + d)
                del source_img
            if source in native_pages and mark in trimmed_passages:
                rect = trimmed_passages[mark]
                parts = [
                    {**p, "bounds": rect} if p["before"] and p["source"] == pages_by_id[source]
                    and p["bounds"] == original else p for p in parts
                ]
                q["_passage"] = (source, start, end, *rect, False)
        crop = compose_crop(img[y:y2, x:x2], parts, read_page)
        if crop is None:
            continue
        success, buf = cv2.imencode(".png", crop)
        if not success:
            continue

        png = buf.tobytes()
        _record_passage(
            q, pages_by_id=pages_by_id, parts=parts, origin=(x, y), crop=crop, png=png,
            tenant_id=tenant_id, exam_id=exam_id, job_id=job_id,
        )
        try:
            result_keys[q_num] = upload_exam_png(
                upload, tenant_id=tenant_id, exam_id=exam_id,
                category="questions", filename=f"q{q_num:03d}.png", png=png,
            )
        except Exception as e:
            logger.warning(
                "CROP_UPLOAD_FAILED | job_id=%s | q=%d | error=%s",
                job_id, q_num, e,
            )

    if questions and not loaded_page:
        logger.warning("CROP_NO_PAGE_IMAGES | job_id=%s", job_id)
    return result_keys


def _crop_and_upload_explanation_images(
    *,
    explanations: List[Dict],
    pages: List[Dict],
    tenant_id: Optional[str],
    exam_id: Optional[str],
    job_id: str,
    paired: bool = False,
    upload: Optional[Callable] = None,
) -> Dict[int, str]:
    """Preserve numbered teacher solution regions as images when available."""
    if not tenant_id or not exam_id or not explanations:
        return {}

    import cv2

    from academy.adapters.ai.detection.exam_pdf_regions import solution_regions, trim_exam_box

    if upload is None:
        try:
            from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage as upload
        except Exception:
            return {}

    pages_by_index = {int(page.get("page_index", 0)): page for page in pages}
    numbers_by_page = defaultdict(list)
    for item in explanations:
        if item.get("question_number"):
            numbers_by_page[item["page_index"]].append(item["question_number"])
    counts = Counter(item.get("question_number") for item in explanations)
    regions = {
        index: solution_regions(pages_by_index[index], numbers)
        for index, numbers in numbers_by_page.items() if index in pages_by_index
    }
    result: Dict[int, str] = {}
    cached_path, image = None, None
    for explanation in explanations:
        number = explanation.get("question_number")
        if explanation.get("continues_on_next_page") or counts[number] != 1:
            continue
        page = pages_by_index.get(int(explanation.get("page_index") or 0))
        if not number or not page:
            continue
        box = regions.get(page["page_index"], {}).get(number)
        if not box:
            # An attached solution file may be scanned or have ambiguous
            # reading order. Keep its full review page instead of guessing.
            if paired or page.get("_exam_layout"):
                continue
            numbers = list(page.get("numbers") or [])
            boxes = list(page.get("boxes") or [])
            if numbers.count(int(number)) != 1 or numbers.index(int(number)) >= len(boxes):
                continue
            box = boxes[numbers.index(int(number))]
        if paired and not explanation.get("image_key"):
            continue
        image_path = str(page.get("image_path") or "")
        if not image_path:
            continue
        if cached_path != image_path:
            image = cv2.imread(image_path)
            cached_path = image_path
        if image is None:
            continue
        x, y, width, height = (int(value) for value in box)
        image_height, image_width = image.shape[:2]
        x, y = max(x, 0), max(y, 0)
        right = min(x + width, image_width)
        bottom = min(y + height, image_height)
        if right <= x or bottom <= y:
            continue
        if page.get("_exam_layout"):
            x, y, width, height = trim_exam_box(image, (x, y, right - x, bottom - y), solution=True)
            right, bottom = x + width, y + height
        success, buffer = cv2.imencode(".png", image[y:bottom, x:right])
        if not success:
            continue
        try:
            result[int(number)] = upload_exam_png(
                upload, tenant_id=tenant_id, exam_id=exam_id,
                category="explanations", filename=f"q{int(number):03d}.png", png=buffer.tobytes(),
            )
        except Exception:
            logger.warning(
                "EXPLANATION_CROP_UPLOAD_FAILED | job_id=%s | q=%s",
                job_id,
                number,
                exc_info=True,
            )
    return result


def _extract_explanations(
    full_text_by_page: Dict[int, str],
    *,
    solution_tail_start: Optional[int] = None,
) -> List[Dict]:
    """
    PDF 텍스트에서 해설 섹션을 찾고, 개별 해설을 번호별로 추출.

    Returns:
        [{ "question_number": int, "text": str, "page_index": int }]
    """
    explanations = []

    for page_idx in sorted(full_text_by_page):
        full_text = full_text_by_page[page_idx]
        if not full_text:
            continue

        in_solution_tail = (
            solution_tail_start is not None
            and page_idx >= solution_tail_start
        )
        marker_match = _EXPLANATION_MARKERS.search(full_text)
        if in_solution_tail:
            # 꼬리의 첫 장에만 표제가 있고 다음 장들은 번호부터 이어지는
            # 실사용 교사용 PDF를 끝까지 해설로 읽는다.
            explanation_section = (
                full_text[marker_match.end():]
                if marker_match
                else full_text
            )
        else:
            if not marker_match:
                continue
            explanation_section = full_text[marker_match.end():]

        logger.info(
            "EXPLANATION_SECTION_FOUND | page=%d | start_pos=%d | length=%d",
            page_idx,
            marker_match.start() if marker_match else 0,
            len(explanation_section),
        )

        # 개별 해설 추출 (번호별)
        matches = list(_EXPLANATION_NUM_RE.finditer(explanation_section))

        if not matches:
            # 번호 없이 해설 전체를 하나로 취급
            clean_text = explanation_section.strip()
            if clean_text:
                explanations.append({
                    "question_number": None,
                    "text": clean_text[:2000],
                    "page_index": page_idx,
                })
            continue

        for i, m in enumerate(matches):
            q_num = int(m.group(1))
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(explanation_section)
            text = explanation_section[start:end].strip()

            if text:
                explanations.append({
                    "question_number": q_num,
                    "text": text[:2000],
                    "page_index": page_idx,
                })

    return explanations
