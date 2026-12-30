"""Teacher review of new source images on a sheet that already has question identities."""

from hashlib import sha256
import json

from rest_framework.exceptions import ValidationError

from apps.domains.exams.models import Exam, ExamQuestion, QuestionExplanation
from apps.domains.exams.services.segmentation_sources import source_keys


def has_image_review(exam):
    return exam.question_proposals.filter(region_meta__image_review_stamp__isnull=False).exists()


def review_status(exam):
    if exam.segmentation_status == Exam.SegmentationStatus.READY and has_image_review(exam):
        return Exam.SegmentationStatus.REVIEW_REQUIRED
    return exam.segmentation_status


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def image_targets(exam, *, lock=False):
    """Only automatic images and unused slots qualify. A concurrent edit invalidates the plan."""
    rows = ExamQuestion.objects.filter(sheet__exam=exam).order_by("number")
    details = QuestionExplanation.objects.filter(question__sheet__exam=exam)
    if lock:
        rows = rows.select_for_update()
        details = details.select_for_update()
    rows = list(rows)
    explanations = {e.question_id: e for e in details}
    editable = {}
    versions = []
    for row in rows:
        meta = row.region_meta or {}
        solution = explanations.get(row.pk)
        versions.append((row.pk, row.number, row.updated_at, row.image_key, meta,
                         solution and (solution.pk, solution.updated_at, solution.source, solution.image_key)))
        if (meta.get("manual_images") or meta.get("manual_explanation") or row.image
                or (row.image_key and not row.image_key.startswith(f"tenants/{exam.tenant_id}/exams/questions/"))
                or (solution and solution.source == QuestionExplanation.Source.MANUAL)):
            continue
        editable[row.number] = row
    stamp = _digest([exam.tenant_id, exam.pk, source_keys(exam), versions])
    return rows, editable, stamp


def apply_image_review(exam, proposals, selected, versions, expected_prefix):
    # Called inside approval's transaction under the exam lock. Keep PKs,
    # grades, points, question kinds, answer keys and existing prose unchanged.
    rows, editable, stamp = image_targets(exam, lock=True)
    if (not rows or not proposals or not selected
            or any((p.region_meta or {}).get("image_review_stamp") != stamp for p in proposals)):
        raise ValidationError({"items": "기존 문항이나 원본이 바뀌었습니다. 다시 확인해 주세요."})
    if any(not versions.get(p.pk) for p in proposals):
        raise ValidationError({"items": "이미지를 다시 불러와 확인해 주세요."})
    for proposal, number, variant, _, _ in selected:
        if number not in editable:
            raise ValidationError({"items": "수동 등록한 문항이나 기존 채점표에 없는 번호는 바꿀 수 없습니다."})
        target = editable[number]
        meta = dict(proposal.region_meta)
        source = meta.get("source_attachment_image_key", "")
        solution_key = source if variant == "source_attachment" else proposal.explanation_image_key
        if (not proposal.problem_image_key.startswith(expected_prefix)
                or (variant == "source_attachment" and not solution_key)
                or (solution_key and not solution_key.startswith(expected_prefix))):
            raise ValidationError({"items": "선택한 문항의 원본 이미지를 확인할 수 없습니다."})
        merged = dict(target.region_meta or {})
        merged.pop("shared_passage_v1", None)
        for key in ("x", "y", "w", "h", "shared_passage_v1", "workbook_ref", "manual_images"):
            if key in meta:
                merged[key] = meta[key]
            else:
                merged.pop(key, None)
        merged.update(page_index=proposal.page_index, detected_number=proposal.detected_number,
                      problem_crop_ratio=proposal.problem_crop_ratio)
        if solution_key:
            for key in ("source_render_mode", "source_attachment_image_key", "source_attachment_requires_review",
                        "explanation_page_index", "manual_explanation"):
                merged[key] = meta.get(key)
            merged["explanation_variant"] = variant
            QuestionExplanation.objects.update_or_create(
                question=target, defaults={
                    "image_key": solution_key,
                    "source": (QuestionExplanation.Source.MANUAL if meta.get("manual_explanation")
                               else QuestionExplanation.Source.SOURCE_FILE),
                    "match_confidence": proposal.match_confidence,
                },
            )
        target.image_key = proposal.problem_image_key
        target.region_meta = merged
        target.save(update_fields=["image_key", "region_meta", "updated_at"])
    exam.segmentation_status = Exam.SegmentationStatus.READY
    exam.save(update_fields=["segmentation_status", "updated_at"])
    exam.question_proposals.all().delete()
    return len(rows)
