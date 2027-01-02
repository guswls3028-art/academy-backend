"""Crop verified, numbered native question papers and their teacher material."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from hashlib import sha256
import logging
from pathlib import Path

from academy.domain.tools.segmentation_review import match_numbered_source
from academy.adapters.ai.detection.numbered_paper import detect_numbered_paper
from academy.adapters.ai.detection.teacher_pdf_regions import detect_teacher_pdf
from academy.application.use_cases.ai.pipelines.exam_image_storage import upload_exam_png

logger = logging.getLogger(__name__)


def _identify(path, role):
    if not Path(path).is_file():
        return None
    with open(path, "rb") as stream:
        if stream.read(5) != b"%PDF-":
            return None
    import fitz

    with fitz.open(path) as doc:
        if len(doc) > 300 or doc.needs_pass:
            return None
        if role not in ("explanation", "answer"):
            header = "".join(doc[i].get_text()[:400] for i in range(min(len(doc), 5)))
            if "DAY" not in header.upper() and "과목코드" not in "".join(header.split()):
                return None
    solutions = detect_teacher_pdf(path)
    if len(solutions) > 500 or any(len(s["_regions"]) > 12 for s in solutions):
        return None
    if role in ("explanation", "answer"):
        return ([], solutions) if solutions else None
    items = detect_numbered_paper(path, solutions[0]["_start_page"] if solutions else None)
    if not items:
        return None
    return items, solutions


def _reference(day, section, printed):
    return {"workbook_ref": [day, section, printed]} if day else {}


def _stack(tiles):
    import numpy as np

    if not tiles or any(not tile.size for tile in tiles):
        raise ValueError("Empty paper fragment")
    if len(tiles) == 1:
        return tiles[0]
    width = max(tile.shape[1] for tile in tiles)
    height = sum(tile.shape[0] for tile in tiles) + (len(tiles) - 1) * 12
    if width * height > 24_000_000:
        raise ValueError("Paper crop pixel limit")
    output = np.full((height, width, 3), 255, np.uint8)
    top = 0
    for tile in tiles:
        output[top:top + tile.shape[0], :tile.shape[1]] = tile
        top += tile.shape[0] + 12
    return output


def _rasterizer(doc):
    """Keep only neighbouring pages resident, even for long multi-day PDFs."""
    import cv2
    from academy.adapters.ai.detection.segment_dispatcher import _pdf_render_dpi

    @lru_cache(maxsize=2)
    def raster(index):
        width, height = doc.page_dimensions(index)
        return doc.render_bgr(index, dpi=_pdf_render_dpi(width, height))

    def region(rect):
        index, x0, y0, x1, y1 = rect
        source = raster(index)
        width, height = doc.page_dimensions(index)
        sx, sy = source.shape[1] / width, source.shape[0] / height
        left, top = max(0, round(x0 * sx)), max(0, round(y0 * sy))
        right, bottom = round(x1 * sx), round(y1 * sy)
        tile = source[top:bottom, left:right]
        # Bounds only: preserve original coloured rules, boxes and underlines.
        mask = cv2.inRange(cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY), 0, 237)
        x, y, w, h = cv2.boundingRect(mask)
        if not w or not h:
            raise ValueError("Blank paper fragment")
        x0, y0 = max(0, x - 9), max(0, y - 9)
        tile = tile[y0:y+h+9, x0:x+w+9]
        return tile.copy(), [left + x0, top + y0, tile.shape[1], tile.shape[0]]

    return raster, region


def _encode(tile):
    import cv2

    ok, buf = cv2.imencode(".png", tile)
    if not ok:
        raise ValueError("PNG encoding failed")
    return buf.tobytes()


@contextmanager
def _png_writer(tenant_id, exam_id, upload):
    """Overlap native encoding with rendering. Only the caller touches MuPDF and the PUT queue."""
    pending = deque()

    def finish():
        task, category, filename, receipt, _ = pending.popleft()
        try:
            key = upload_exam_png(
                upload, tenant_id=tenant_id, exam_id=exam_id,
                category=category, filename=filename, png=task.result(),
            )
            receipt["key"] = key
        except Exception:
            logger.warning("NUMBERED_PNG_FAILED | category=%s name=%s", category, filename, exc_info=True)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="exam-encode") as pool:
        def store(tile, category, filename):
            receipt = {"key": ""}
            if tenant_id and exam_id:
                while pending and (len(pending) >= 2 or pending[0][-1] + tile.nbytes > 32 * 1024 * 1024):
                    finish()
                pending.append((pool.submit(_encode, tile), category, filename, receipt, tile.nbytes))
            return receipt

        try:
            yield store
        finally:
            while pending:
                finish()


def _questions(items, region, store, scope):
    questions = []
    for position, item in enumerate(items, 1):
        page = item.body[0][0]
        row = {
            "number": position, "original_number": item.number, "page_index": page,
            "bbox": [0, 0, 0, 0], "text": None,
            **_reference(item.day, item.section, item.number),
        }
        try:
            first, row["bbox"] = region(item.body[0])
            body = _stack([first] + [region(part)[0] for part in item.body[1:]])
            if item.context:
                context = _stack([region(part)[0] for part in item.context])
                body = _stack([context, body])
                group = f"{scope}/{item.context}"
                row["shared_passage_v1"] = {
                    "group": sha256(group.encode()).hexdigest(),
                    "offset": 0, "width": context.shape[1], "height": context.shape[0],
                    "number": position,
                }
            row["_png"] = store(body, "questions", f"q{position:03d}.png")
        except Exception:
            logger.warning("NUMBERED_PAPER_IMAGE_FAILED | page=%s position=%s", page, position, exc_info=True)
        questions.append(row)
    return questions


def _support(solutions, raster, region, store, role):
    originals, crops = {}, {}
    for index, source in enumerate(solutions, 1):
        page = source["page_index"]
        if page not in originals:
            try:
                category = "answer-sources" if role == "answer" else "explanation-sources"
                originals[page] = store(raster(page), category, f"page-{page+1:03d}.png")
            except Exception:
                logger.warning("NUMBERED_SUPPORT_PAGE_FAILED | page=%s", page, exc_info=True)
                originals[page] = {}
        if role != "answer":
            try:
                crop = _stack([region(piece)[0] for piece in source["_regions"]])
                crops[index] = store(crop, "explanations", f"q{index:03d}.png")
            except Exception:
                logger.warning("NUMBERED_SUPPORT_IMAGE_FAILED | page=%s position=%s", page, index, exc_info=True)
    return originals, crops


def _resolve_images(questions, solutions, originals, crops, failed, role, expect_images):
    def stored(receipt):
        key = receipt.get("key", "")
        return "" if key in failed else key

    keys, explanations, answers = {}, [], []
    for row in questions:
        key = stored(row.pop("_png", {}))
        if key:
            keys[row["number"]] = key
            if "shared_passage_v1" in row:
                # upload_exam_png uses the encoded bytes' SHA-256 as the parent directory.
                row["shared_passage_v1"]["png"] = key.rsplit("/", 2)[-2]
        else:
            row.pop("shared_passage_v1", None)
            if expect_images:
                row["quality_flags"] = ["image_missing"]
    for index, source in enumerate(solutions, 1):
        page = source["page_index"]
        original = stored(originals[page])
        number = source["question_number"]
        common = {
            "question_number": number, "page_index": page,
            "match_confidence": 1.0, "source": "source_file",
            **_reference(source["day"], source["section"], number),
        }
        if source["answer"]:
            answers.append({**common, "answer": source["answer"], "source_image_key": original,
                            "source_text": source["text"][:500]})
        if role != "answer":
            key = stored(crops.get(index, {}))
            entry = {**common, "text": source["text"][:2000], "image_key": key or original,
                     "source_attachment_requires_review": bool(original),
                     "source_render_mode": "source_page_preserved" if original else ""}
            if key:
                entry.update(source_attachment_image_key=original, source_render_mode="source_region_preserved")
            explanations.append(entry)
    return keys, explanations, answers


def numbered_pdf_result(path, role, tenant_id, exam_id, job_id, progress, *, workbook=False):
    """Return None for unrecognised papers before producing any stored objects."""
    try:
        plan = _identify(path, role)
    except Exception:
        logger.warning("NUMBERED_PAPER_LAYOUT_UNAVAILABLE | job=%s", job_id, exc_info=True)
        return None
    if not plan:
        return None

    from academy.adapters.tools.pymupdf_renderer import PdfDocument

    items, solutions = plan

    uploads = nullcontext((None, set()))
    if tenant_id and exam_id:
        from apps.infrastructure.storage.exam_images import exam_png_uploads

        uploads = exam_png_uploads()

    questions = []
    with (PdfDocument(path) as doc, uploads as (upload, failed),
          _png_writer(tenant_id, exam_id, upload) as store):
        raster, region = _rasterizer(doc)
        result = {"exam_id": exam_id, "page_count": doc.page_count()}
        if items:
            progress("segmenting", 50, 2, "문항 분할")
            questions = _questions(
                items, region, store, f"{tenant_id}/{exam_id}/{job_id}",
            )
            if workbook:
                result["_workbook_prompts"] = {
                    position: doc.region_text(item.body[0])
                    for position, item in enumerate(items, 1)
                    if item.day and item.context and len(item.body) == 1
                }
            progress("extracting_text", 75, 3, "해설 추출")
        originals, crops = _support(solutions, raster, region, store, role)
        raster.cache_clear()
    keys, explanations, answers = _resolve_images(
        questions, solutions, originals, crops, failed, role, bool(tenant_id and exam_id),
    )
    issues = []
    if tenant_id and exam_id:
        if any(not e["image_key"] or (
            e["source_render_mode"] == "source_region_preserved" and not e["source_attachment_image_key"]
        ) for e in explanations):
            issues.append("explanation_source_processing_failed")
        if any(e["source_render_mode"] == "source_page_preserved" for e in explanations):
            issues.append("explanation_source_preserved_manual_review")
        if any(not a["source_image_key"] for a in answers) and role != "explanation":
            issues.append("answer_source_processing_failed")
    if issues:
        result["source_issues"] = issues
    if not items:
        entries = answers if role == "answer" else explanations
        return {
            **result, "source_role": role, "source_entry_count": len(entries),
            "recognition_status": "recognized" if entries else "unrecognized", "ocr_augmented": False,
            "source_issues": issues if entries else [f"{role}_entries_not_recognized"],
            **({"teacher_key_candidates": answers} if role == "explanation" and answers else {}),
            "answers" if role == "answer" else "explanations": entries,
        }
    progress("matching", 85, 4, "문항·해설 매칭")
    paired, ambiguous, extra = match_numbered_source(questions, explanations)
    key, conflicts, extra_answers = match_numbered_source(questions, answers)
    if extra_answers and len(key) == len(items):
        key = {}
    progress("cropping", 90, 5, "문항 이미지 저장")
    return {
        **result, "boxes": [q["bbox"] for q in questions], "questions": questions,
        "question_image_keys": keys, "explanations": list(paired.values()),
        "unmatched_teacher_explanation_numbers": sorted(extra),
        "unmatched_answer_numbers": sorted(extra_answers),
        "ambiguous_question_numbers": sorted(ambiguous | conflicts),
        "total_questions": len(questions), "is_pdf": True, "segmentation_method": "text",
        **({"answers": list(key.values()), "answer_source_mode": "embedded_numbered_key"} if answers else {}),
    }
