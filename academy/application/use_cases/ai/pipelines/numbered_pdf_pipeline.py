"""Crop verified, numbered native question papers and their teacher material."""
from __future__ import annotations

from contextlib import nullcontext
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
    import numpy as np
    from academy.adapters.ai.detection.segment_dispatcher import _pdf_render_dpi

    @lru_cache(maxsize=2)
    def raster(index):
        width, height = doc.page_dimensions(index)
        image = doc.render_page(index, dpi=_pdf_render_dpi(width, height))
        return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)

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


def _store(tile, tenant_id, exam_id, category, filename, upload):
    if not tenant_id or not exam_id:
        return "", ""
    import cv2

    ok, buf = cv2.imencode(".png", tile)
    if not ok:
        raise ValueError("PNG encoding failed")
    png = buf.tobytes()
    key = upload_exam_png(
        upload, tenant_id=tenant_id, exam_id=exam_id,
        category=category, filename=filename, png=png,
    )
    return key, sha256(png).hexdigest()


def _questions(items, region, store, scope, expect_images):
    questions = []
    keys = {}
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
            key, digest = store(body, "questions", f"q{position:03d}.png")
            if key:
                keys[position] = key
                if item.context:
                    group = f"{scope}/{item.context}"
                    row["shared_passage_v1"] = {
                        "group": sha256(group.encode()).hexdigest(), "png": digest,
                        "offset": 0, "width": context.shape[1], "height": context.shape[0],
                        "number": position,
                    }
        except Exception:
            logger.warning("NUMBERED_PAPER_IMAGE_FAILED | page=%s position=%s", page, position, exc_info=True)
        if expect_images and position not in keys:
            row["quality_flags"] = ["image_missing"]
        questions.append(row)
    return questions, keys


def _support(solutions, raster, region, store, role):
    originals, explanations, answers = {}, [], []
    for index, source in enumerate(solutions, 1):
        page = source["page_index"]
        if page not in originals:
            try:
                category = "answer-sources" if role == "answer" else "explanation-sources"
                originals[page] = store(raster(page), category, f"page-{page+1:03d}.png")[0]
            except Exception:
                logger.warning("NUMBERED_SUPPORT_PAGE_FAILED | page=%s", page, exc_info=True)
                originals[page] = ""
        original = originals[page]
        number = source["question_number"]
        common = {
            "question_number": number, "page_index": page,
            "match_confidence": 1.0, "source": "source_file",
            **_reference(source["day"], source["section"], number),
        }
        if source["answer"]:
            answers.append({**common, "answer": source["answer"], "source_image_key": original,
                            "source_text": source["text"][:500]})
        if role == "answer":
            continue
        entry = {**common, "text": source["text"][:2000], "image_key": original,
                 "source_attachment_requires_review": bool(original),
                 "source_render_mode": "source_page_preserved" if original else ""}
        try:
            crop = _stack([region(piece)[0] for piece in source["_regions"]])
            key = store(crop, "explanations", f"q{index:03d}.png")[0]
            if key:
                entry.update(image_key=key, source_attachment_image_key=original,
                             source_render_mode="source_region_preserved")
        except Exception:
            logger.warning("NUMBERED_SUPPORT_IMAGE_FAILED | page=%s position=%s", page, index, exc_info=True)
        explanations.append(entry)
    return explanations, answers


def _remove_failed_images(failed, questions, keys, explanations, answers):
    for row in questions:
        if keys.get(row["number"]) in failed:
            del keys[row["number"]]
            row.pop("shared_passage_v1", None)
            row["quality_flags"] = ["image_missing"]
    for entry in explanations:
        if entry.get("source_attachment_image_key") in failed:
            entry["source_attachment_image_key"] = ""
            entry["source_attachment_requires_review"] = False
        if entry["image_key"] in failed:
            original = entry.pop("source_attachment_image_key", "")
            entry.update(image_key=original, source_attachment_requires_review=bool(original),
                         source_render_mode="source_page_preserved" if original else "")
    for answer in answers:
        if answer["source_image_key"] in failed:
            answer["source_image_key"] = ""


def numbered_pdf_result(path, role, tenant_id, exam_id, job_id, progress):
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

    questions, keys = [], {}
    with PdfDocument(path) as doc, uploads as (upload, failed):
        def store(tile, category, filename):
            return _store(tile, tenant_id, exam_id, category, filename, upload)

        raster, region = _rasterizer(doc)
        result = {"exam_id": exam_id, "page_count": doc.page_count()}
        if items:
            progress("segmenting", 50, 2, "문항 분할")
            questions, keys = _questions(
                items, region, store, f"{tenant_id}/{exam_id}/{job_id}", bool(tenant_id and exam_id),
            )
            progress("extracting_text", 75, 3, "해설 추출")
        explanations, answers = _support(solutions, raster, region, store, role)
        raster.cache_clear()
    if failed:
        _remove_failed_images(failed, questions, keys, explanations, answers)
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
