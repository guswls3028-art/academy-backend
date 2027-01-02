from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from functools import cache
from io import BytesIO
import logging
import uuid

from django.db import transaction
from apps.support.exams.workbook_grading import validate_key_edit
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.exams.services.image_review import apply_image_review, image_targets, review_status
from apps.domains.exams.views.question_images import image_version
from apps.domains.exams.models import (
    AnswerKey,
    Exam,
    ExamQuestion,
    ExamQuestionProposal,
    QuestionExplanation,
    Sheet,
)
from apps.infrastructure.storage.r2 import generate_presigned_get_url_storage, storage_request
from apps.infrastructure.storage.r2 import (
    delete_object_r2_storage,
    get_object_bytes_r2_storage,
    upload_fileobj_to_r2_storage,
)
from academy.adapters.tools.hwp_endnote_images import crop_problem_from_endnote
from academy.domain.tools.segmentation_review import NUMBER_WARNINGS


logger = logging.getLogger(__name__)
_MIN_PROBLEM_CROP_RATIO = 0.08
_MAX_PROBLEM_CROP_RATIO = 0.98
_MAX_EXPLANATION_IMAGE_BYTES = 10 * 1024 * 1024


def _needs_warning_review(proposals):
    return any(
        meta.get("quality_flags") or any(meta.get(field) for field in NUMBER_WARNINGS)
        for proposal in proposals
        if isinstance((meta := proposal.region_meta), dict)
    )


def _retire_replaced_crops(tenant_id, exam_id, keys):
    """Only retire unreferenced, legacy proposal crops after the outer commit."""
    prefix = f"tenants/{tenant_id}/exams/questions/{exam_id}/"
    for key in keys:
        # Hash-scoped assets may be reused by an in-flight idempotent retry.
        # Copied exams can reference a crop owned by an earlier source exam.
        if not key.startswith(prefix):
            continue
        name = key[len(prefix):]
        if not (name.startswith("q") and name.endswith(".png") and name[1:-4].isdigit()):
            continue
        try:
            if ExamQuestion.objects.filter(sheet__exam__tenant_id=tenant_id, image_key=key).exists():
                continue
            if ExamQuestionProposal.objects.filter(exam__tenant_id=tenant_id, problem_image_key=key).exists():
                continue
            delete_object_r2_storage(key=key)
        except Exception:
            logger.warning("segmentation old crop cleanup failed", exc_info=True)


class ExamSegmentationReviewView(APIView):
    permission_classes = [TenantResolvedAndStaff]

    @storage_request()
    def get(self, request, exam_id: int):
        exam = Exam.objects.filter(
            id=int(exam_id),
            tenant=request.tenant,
            exam_type=Exam.ExamType.REGULAR,
        ).first()
        if not exam:
            return Response({"detail": "시험을 찾을 수 없습니다."}, status=404)
        expected_prefix = f"tenants/{int(request.tenant.id)}/exams/"

        @cache
        def proposal_url(key: str) -> str:
            if not key or not key.startswith(expected_prefix):
                return ""
            return generate_presigned_get_url_storage(key=key, expires_in=3600)

        proposals = list(exam.question_proposals.all())
        proposal_meta = [
            item.region_meta
            for item in proposals
            if isinstance(item.region_meta, dict)
        ]
        existing_numbers = []
        if any(meta.get("image_review_stamp") for meta in proposal_meta):
            _, editable, stamp = image_targets(exam)
            if any(meta.get("image_review_stamp") != stamp for meta in proposal_meta):
                return Response({"detail": "기존 문항이 변경됐습니다. 원본을 다시 확인해 주세요."}, status=409)
            existing_numbers = sorted(editable)
        paired_source_status = next(
            (
                str(meta.get("paired_source_status") or "")
                for meta in proposal_meta
                if meta.get("paired_source_status")
            ),
            "",
        )
        source_issues = list(
            dict.fromkeys(
                str(issue)
                for meta in proposal_meta
                for issue in (meta.get("source_issues") or [])
                if issue
            )
        )
        return Response(
            {
                "exam_id": int(exam.id),
                "status": review_status(exam),
                "existing_question_numbers": existing_numbers,
                "grading_mode": exam.grading_mode,
                "choice_question_count": exam.choice_question_count,
                "source_filename": exam.source_filename,
                **{
                    field: sorted({n for meta in proposal_meta for n in meta.get(field, [])})
                    for field in NUMBER_WARNINGS
                },
                "requires_segmentation_acknowledgement": _needs_warning_review(proposals),
                "paired_source_status": paired_source_status,
                "source_issues": source_issues,
                "answer_source_requested": any(
                    bool(meta.get("answer_source_requested"))
                    for meta in proposal_meta
                ),
                "explanation_source_requested": any(
                    bool(meta.get("explanation_source_requested"))
                    for meta in proposal_meta
                ),
                "items": [
                    {
                        "id": int(item.id),
                        "position": item.position,
                        "image_version": image_version(item),
                        "manual_images": bool((item.region_meta or {}).get("manual_images")),
                        "manual_explanation": bool((item.region_meta or {}).get("manual_explanation")),
                        "number": item.number,
                        "detected_number": item.detected_number,
                        "quality_flags": (item.region_meta or {}).get("quality_flags", []),
                        "page_index": item.page_index,
                        "explanation_page_index": (item.region_meta or {}).get("explanation_page_index"),
                        "included": item.included,
                        "engine": item.engine,
                        "problem_crop_ratio": item.problem_crop_ratio,
                        "crop_adjustable": bool(
                            item.engine in {"hwp_endnote", "hwpx_endnote"}
                            and not (item.region_meta or {}).get("manual_images")
                            and item.explanation_image_key
                        ),
                        "problem_image_url": proposal_url(item.problem_image_key),
                        "explanation_text": item.explanation_text,
                        "explanation_text_requires_review": bool(
                            item.explanation_text and (not item.explanation_image_key
                                                       or (item.region_meta or {}).get("manual_explanation"))
                        ),
                        "explanation_image_url": proposal_url(item.explanation_image_key),
                        "source_render_mode": str(
                            (item.region_meta or {}).get("source_render_mode") or ""
                        ),
                        "source_attachment_image_url": proposal_url(
                            str(
                                (item.region_meta or {}).get(
                                    "source_attachment_image_key"
                                )
                                or ""
                            ),
                        ),
                        "source_attachment_requires_review": bool(
                            (item.region_meta or {}).get(
                                "source_attachment_requires_review"
                            )
                        ),
                        "has_teacher_explanation": bool(
                            item.explanation_text or item.explanation_image_key
                        ),
                        "answer": str(
                            (item.region_meta or {}).get("answer_candidate") or ""
                        ),
                        "answer_source_image_url": proposal_url(
                            str(
                                (item.region_meta or {}).get(
                                    "answer_source_image_key"
                                )
                                or ""
                            ),
                        ),
                        "answer_missing": bool(
                            (item.region_meta or {}).get("answer_missing")
                        ),
                        "explanation_missing": bool(
                            (item.region_meta or {}).get("explanation_missing")
                        ),
                    }
                    for item in proposals
                ],
            }
        )


class ExamSegmentationApproveView(APIView):
    permission_classes = [TenantResolvedAndStaff]

    def post(self, request, exam_id: int):
        raw_items = request.data.get("items")
        if not isinstance(raw_items, list):
            raise ValidationError({"items": "검수한 문항 목록이 필요합니다."})

        requested: dict[
            int,
            tuple[int, bool, float | None, str, bool, str | None],
        ] = {}
        for raw in raw_items:
            try:
                proposal_id = int(raw.get("id"))
                number = int(raw.get("number"))
                included = raw.get("included", True)
                raw_ratio = raw.get("problem_crop_ratio")
                crop_ratio = float(raw_ratio) if raw_ratio is not None else None
                explanation_variant = str(
                    raw.get("explanation_variant") or "reconstructed"
                )
                include_explanation_text = raw.get("include_explanation_text", True)
                answer = None
                if "answer" in raw:
                    raw_answer = raw.get("answer")
                    if isinstance(raw_answer, (dict, list, tuple)):
                        raise ValueError
                    answer = "" if raw_answer is None else str(raw_answer).strip()
            except (AttributeError, TypeError, ValueError):
                raise ValidationError({"items": "문항 번호를 다시 확인해 주세요."})
            if not isinstance(included, bool):
                raise ValidationError({"items": "포함 여부를 다시 확인해 주세요."})
            if not isinstance(include_explanation_text, bool):
                raise ValidationError({"items": "자동 인식 해설 사용 여부를 다시 확인해 주세요."})
            if proposal_id <= 0 or number <= 0 or number > 999:
                raise ValidationError({"items": "문항 번호는 1~999만 가능합니다."})
            if explanation_variant not in {"reconstructed", "source_attachment"}:
                raise ValidationError(
                    {"items": "해설 원본 선택을 다시 확인해 주세요."}
                )
            if answer is not None and len(answer) > 500:
                raise ValidationError(
                    {"items": "정답은 문항당 500자 이내로 입력해 주세요."}
                )
            if proposal_id in requested:
                raise ValidationError({"items": "같은 후보가 중복되었습니다."})
            requested[proposal_id] = (
                number,
                included,
                crop_ratio,
                explanation_variant,
                include_explanation_text,
                answer,
            )

        exam_snapshot = Exam.objects.filter(
            id=int(exam_id),
            tenant=request.tenant,
            exam_type=Exam.ExamType.REGULAR,
        ).first()
        if not exam_snapshot:
            return Response({"detail": "시험을 찾을 수 없습니다."}, status=404)
        if review_status(exam_snapshot) != Exam.SegmentationStatus.REVIEW_REQUIRED:
            return Response(
                {"detail": "검수 대기 중인 시험만 확정할 수 있습니다."},
                status=status.HTTP_409_CONFLICT,
            )

        proposal_snapshot = list(
            ExamQuestionProposal.objects.filter(exam=exam_snapshot).order_by(
                "position", "id"
            )
        )
        if set(requested) != {int(item.id) for item in proposal_snapshot}:
            raise ValidationError({"items": "검수 후보가 변경되었습니다. 새로고침해 주세요."})

        versions = {int(raw["id"]): raw.get("image_version") for raw in raw_items}

        def check_warning_review(proposals):
            for item in proposals:
                version = versions[item.id]
                if (version is not None or (item.region_meta or {}).get("manual_images")) and version != image_version(item):
                    raise ValidationError({"items": "문항 이미지가 바뀌었습니다. 다시 확인한 뒤 확정해 주세요."})
            if request.data.get("acknowledge_segmentation_warnings") is not True and _needs_warning_review(proposals):
                raise ValidationError({"items": "원본과 대조해 누락 번호와 문항 이미지를 확인한 뒤 확정해 주세요."})

        check_warning_review(proposal_snapshot)
        staged_problem_keys: dict[int, str] = {}
        staged_ratios: dict[int, float] = {}
        old_problem_keys: set[str] = set()
        expected_prefix = f"tenants/{int(request.tenant.id)}/exams/"

        try:
            for proposal in proposal_snapshot:
                _, included, requested_ratio, _, _, _ = requested[int(proposal.id)]
                if not included or requested_ratio is None:
                    continue
                if abs(requested_ratio - float(proposal.problem_crop_ratio)) < 0.0001:
                    continue
                if not _MIN_PROBLEM_CROP_RATIO <= requested_ratio <= _MAX_PROBLEM_CROP_RATIO:
                    raise ValidationError(
                        {"items": "문제 영역은 원본 높이의 8~98% 사이여야 합니다."}
                    )
                if (
                    proposal.engine not in {"hwp_endnote", "hwpx_endnote"}
                    or (proposal.region_meta or {}).get("manual_images")
                    or not proposal.explanation_image_key.startswith(expected_prefix)
                    or not proposal.problem_image_key.startswith(expected_prefix)
                ):
                    raise ValidationError(
                        {"items": "이 문항은 원본 문제 영역을 조절할 수 없습니다."}
                    )
                source = get_object_bytes_r2_storage(
                    key=proposal.explanation_image_key,
                    max_bytes=_MAX_EXPLANATION_IMAGE_BYTES,
                )
                if not source:
                    raise ValidationError(
                        {"items": f"{proposal.number}번 원본 해설 이미지를 불러오지 못했습니다."}
                    )
                new_key = (
                    f"tenants/{int(request.tenant.id)}/exams/questions/"
                    f"{int(exam_snapshot.id)}/q{proposal.number:03d}-"
                    f"p{int(proposal.id)}-r{round(requested_ratio * 10000):04d}-"
                    f"{uuid.uuid4().hex[:8]}.png"
                )
                upload_fileobj_to_r2_storage(
                    fileobj=BytesIO(
                        crop_problem_from_endnote(source, requested_ratio)
                    ),
                    key=new_key,
                    content_type="image/png",
                )
                staged_problem_keys[int(proposal.id)] = new_key
                staged_ratios[int(proposal.id)] = requested_ratio
                old_problem_keys.add(proposal.problem_image_key)

            with transaction.atomic():
                exam = Exam.objects.select_for_update().filter(
                    id=int(exam_id),
                    tenant=request.tenant,
                    exam_type=Exam.ExamType.REGULAR,
                ).first()
                if not exam:
                    raise ValidationError({"items": "시험을 찾을 수 없습니다."})
                if review_status(exam) != Exam.SegmentationStatus.REVIEW_REQUIRED:
                    raise ValidationError({"items": "검수 상태가 변경되었습니다."})
                proposals = list(
                    ExamQuestionProposal.objects.select_for_update()
                    .filter(exam=exam)
                    .order_by("position", "id")
                )
                if set(requested) != {int(item.id) for item in proposals}:
                    raise ValidationError(
                        {"items": "검수 후보가 변경되었습니다. 새로고침해 주세요."}
                    )
                check_warning_review(proposals)
                selected = [
                    (
                        item,
                        requested[int(item.id)][0],
                        requested[int(item.id)][3],
                        requested[int(item.id)][4],
                        (
                            requested[int(item.id)][5]
                            if requested[int(item.id)][5] is not None
                            else str(
                                (item.region_meta or {}).get("answer_candidate")
                                or ""
                            ).strip()
                        ),
                    )
                    for item in proposals
                    if requested[int(item.id)][1]
                ]
                numbers = [number for _, number, _, _, _ in selected]
                if not selected:
                    raise ValidationError({"items": "한 문항 이상 포함해 주세요."})
                if len(numbers) != len(set(numbers)):
                    raise ValidationError({"items": "문항 번호가 중복되었습니다."})

                refresh = any((p.region_meta or {}).get("image_review_stamp") for p in proposals)
                if refresh:
                    if request.data.get("review_existing_images") is not True or staged_problem_keys:
                        raise ValidationError({"items": "기존 문항의 이미지 변경을 확인해 주세요."})
                    total = apply_image_review(exam, proposals, selected, versions, expected_prefix)
                    return Response({"exam_id": exam.pk, "status": exam.segmentation_status,
                                     "total_questions": total})
                if request.data.get("review_existing_images") or ExamQuestion.objects.filter(sheet__exam=exam).exists():
                    raise ValidationError({"items": "이미 확정된 문항이 있어 덮어쓰지 않았습니다."})

                total = len(selected)
                if "reviewed_grading_mode" in request.data and (
                    request.data.get("reviewed_grading_mode") != exam.grading_mode
                    or request.data.get("reviewed_choice_count") != exam.choice_question_count
                ):
                    raise ValidationError({"items": "채점 설정이 바뀌었습니다. 검수 후보를 다시 불러와 주세요."})
                if "mixed_choice_count" in request.data and (
                    exam.grading_mode != Exam.GradingMode.MIXED
                    or "reviewed_grading_mode" not in request.data
                ):
                    raise ValidationError({"items": "혼합형 시험의 선택형 문항 수를 다시 확인해 주세요."})
                if exam.grading_mode == Exam.GradingMode.MIXED and total < 2:
                    raise ValidationError({
                        "items": "혼합형 시험은 선택형과 답변형을 각각 한 문항 이상 수록해 주세요."
                    })
                if exam.grading_mode in (Exam.GradingMode.CHOICE, Exam.GradingMode.MIXED):
                    # OMR has exactly one slot per consecutive confirmed number.
                    # Keep the printed number on the proposal, never fill phantom slots.
                    if set(numbers) != set(range(1, total + 1)):
                        raise ValidationError({
                            "items": f"OMR 채점을 위해 수록 번호를 1번부터 {total}번까지 맞춰 주세요."
                        })
                    selected.sort(key=lambda entry: entry[1])
                if exam.grading_mode == Exam.GradingMode.CHOICE:
                    choice_count = total
                elif exam.grading_mode == Exam.GradingMode.WRITTEN:
                    choice_count = 0
                else:
                    # Never silently turn a choice question into an essay when
                    # an essay was missed or excluded during review.
                    choice_count = request.data.get("mixed_choice_count", exam.choice_question_count)
                    if type(choice_count) is not int or not 1 <= choice_count < total:
                        raise ValidationError({
                            "items": f"혼합형은 선택형 문항 수를 1~{total - 1}개로 지정하거나 빠진 문항을 보완해 주세요."
                        })

                validate_key_edit(
                    exam,
                    {str(n): (p.region_meta or {}).get("answer_candidate") for p, n, _, _, _ in selected},
                    {str(n): answer for _, n, _, _, answer in selected},
                    reviewed_choice_count=choice_count,
                )
                answer_source_requested = any(
                    bool((proposal.region_meta or {}).get("answer_source_requested"))
                    for proposal in proposals
                )
                missing_choice_numbers = [
                    number
                    for index, (_, number, _, _, answer) in enumerate(
                        selected,
                        start=1,
                    )
                    if index <= choice_count and not answer
                ]
                if answer_source_requested and missing_choice_numbers:
                    missing_labels = ", ".join(
                        f"{number}번" for number in missing_choice_numbers[:10]
                    )
                    raise ValidationError(
                        {
                            "items": (
                                f"정답이 인식되지 않은 선택형 문항({missing_labels})의 "
                                "정답을 확인해 주세요."
                            )
                        }
                    )

                sheet, _ = Sheet.objects.get_or_create(
                    exam=exam,
                    defaults={"name": "MAIN"},
                )
                sheet.name = "MAIN"
                sheet.total_questions = total
                sheet.choice_count = choice_count
                sheet.essay_count = max(total - choice_count, 0)
                sheet.save(
                    update_fields=[
                        "name",
                        "total_questions",
                        "choice_count",
                        "essay_count",
                        "updated_at",
                    ]
                )

                maximum = Decimal(str(exam.max_score or 0))
                if not maximum.is_finite() or maximum < 0:
                    raise ValidationError({"items": "시험 만점을 0 이상의 수로 설정한 뒤 다시 확정해 주세요."})
                total_cents = int((maximum * 100).to_integral_value(rounding=ROUND_HALF_UP))
                base_cents, extra_cents = divmod(total_cents, total)
                answers: dict[str, str] = {}
                for index, (
                    proposal,
                    number,
                    explanation_variant,
                    include_explanation_text,
                    answer,
                ) in enumerate(
                    selected,
                    start=1,
                ):
                    source_attachment_key = str(
                        (proposal.region_meta or {}).get(
                            "source_attachment_image_key"
                        )
                        or ""
                    )
                    if explanation_variant == "source_attachment" and not (
                        source_attachment_key.startswith(expected_prefix)
                    ):
                        raise ValidationError(
                            {"items": "선택한 삽입 그림 원본을 확인할 수 없습니다."}
                        )
                    question = ExamQuestion.objects.create(
                        sheet=sheet,
                        number=number,
                        image_key=staged_problem_keys.get(
                            int(proposal.id), proposal.problem_image_key
                        ),
                        region_meta={
                            **(proposal.region_meta or {}),
                            "page_index": proposal.page_index,
                            "detected_number": proposal.detected_number,
                            "problem_crop_ratio": staged_ratios.get(
                                int(proposal.id), proposal.problem_crop_ratio
                            ),
                            "explanation_variant": explanation_variant,
                        },
                        question_kind=(
                            ExamQuestion.QuestionKind.CHOICE
                            if index <= choice_count
                            else ExamQuestion.QuestionKind.ESSAY
                        ),
                        score=(base_cents + int(index <= extra_cents)) / 100,
                    )
                    explanation_text = (
                        proposal.explanation_text if include_explanation_text
                        and not (proposal.region_meta or {}).get("manual_explanation") else ""
                    )
                    if explanation_text or proposal.explanation_image_key:
                        QuestionExplanation.objects.create(
                            question=question,
                            text=explanation_text,
                            image_key=(
                                source_attachment_key
                                if explanation_variant == "source_attachment"
                                else proposal.explanation_image_key
                            ),
                            source=(
                                QuestionExplanation.Source.MANUAL
                                if (proposal.region_meta or {}).get("manual_explanation")
                                and explanation_variant != "source_attachment"
                                else QuestionExplanation.Source.SOURCE_FILE
                            ),
                            match_confidence=None if (proposal.region_meta or {}).get("manual_explanation") else proposal.match_confidence,
                        )
                    if answer:
                        answers[str(question.id)] = answer

                if answers:
                    AnswerKey.objects.update_or_create(
                        exam=exam,
                        defaults={"answers": answers},
                    )

                exam.choice_question_count = choice_count
                exam.segmentation_status = Exam.SegmentationStatus.READY
                exam.save(
                    update_fields=[
                        "choice_question_count",
                        "segmentation_status",
                        "updated_at",
                    ]
                )
                ExamQuestionProposal.objects.filter(exam=exam).delete()
        except Exception:
            for key in staged_problem_keys.values():
                try:
                    delete_object_r2_storage(key=key)
                except Exception:
                    logger.warning(
                        "segmentation recrop cleanup failed",
                        extra={"key": key},
                        exc_info=True,
                    )
            raise

        if old_problem_keys:
            transaction.on_commit(lambda: _retire_replaced_crops(
                int(request.tenant.id), int(exam_id), old_problem_keys,
            ))

        try:
            from apps.domains.ai.contracts import dispatch_job

            dispatch_job(
                job_type="matchup_index_exam",
                payload={"exam_id": str(exam.id), "tenant_id": str(exam.tenant_id)},
                tenant_id=str(exam.tenant_id),
                source_domain="matchup_index",
                source_id=str(exam.id),
            )
        except Exception:
            # 문항 확정은 정본이며 유사문항 인덱싱 실패와 분리한다.
            pass
        return Response(
            {
                "exam_id": int(exam.id),
                "status": exam.segmentation_status,
                "total_questions": total,
            }
        )
