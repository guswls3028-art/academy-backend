from __future__ import annotations

from django.db import transaction
from apps.support.exams.workbook_grading import validate_key_edit
from rest_framework.viewsets import ModelViewSet
from rest_framework.exceptions import ValidationError

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.exams.models import AnswerKey, Exam
from apps.domains.exams.serializers.answer_key import AnswerKeySerializer
from apps.domains.exams.services.template_resolver import (
    assert_template_editable,
    resolve_structure_exam,
)
from apps.domains.exams.services.structure_copy_service import (
    ensure_regular_exam_owns_structure,
    remap_answer_keys,
)

from apps.support.submissions.dependencies import regrade_exam_submissions


class AnswerKeyViewSet(ModelViewSet):
    serializer_class = AnswerKeySerializer
    permission_classes = [TenantResolvedAndStaff]

    def _regrade_changed_answers(self, response):
        owner_id = getattr(self, "_changed_answer_owner_id", None)
        if owner_id is None:
            return response
        tenant = self.request.tenant
        owner = Exam.objects.get(id=owner_id, tenant=tenant)
        regular_exams = [owner] if owner.exam_type == Exam.ExamType.REGULAR else []
        if owner.exam_type == Exam.ExamType.TEMPLATE:
            regular_exams.extend(
                exam for exam in Exam.objects.filter(
                    tenant=tenant, exam_type=Exam.ExamType.REGULAR,
                    template_exam_id=owner.id,
                ) if resolve_structure_exam(exam).id == owner.id
            )
        summaries = []
        for exam in regular_exams:
            summary = regrade_exam_submissions(
                tenant=tenant, exam_id=exam.id, actor="AnswerKeyViewSet",
            )
            if summary["failed"]:
                raise ValidationError({
                    "detail": "정답 변경 후 재채점에 실패해 변경을 취소했습니다. 재시도해 주세요.",
                    "regrade": summary,
                })
            summaries.append(summary)
        response.data["regrade"] = summaries
        return response

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        return self._regrade_changed_answers(super().create(request, *args, **kwargs))

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return self._regrade_changed_answers(super().update(request, *args, **kwargs))

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return AnswerKey.objects.none()
        qs = AnswerKey.objects.filter(exam__tenant=tenant).select_related("exam").distinct().order_by("id")

        exam_id = self.request.query_params.get("exam")
        if not exam_id:
            return qs

        try:
            eid = int(exam_id)
        except (TypeError, ValueError):
            raise ValidationError({"exam": "must be integer"})

        exam = Exam.objects.filter(id=eid, tenant=tenant).first()
        if not exam:
            return qs.none()
        owner_exam = resolve_structure_exam(exam)
        if owner_exam.tenant_id != tenant.id:
            return qs.none()
        return qs.filter(exam_id=owner_exam.id)

    def _validate_exam_scope(self, exam: Exam):
        tenant = getattr(self.request, "tenant", None)
        if not tenant or exam.tenant_id != tenant.id:
            raise ValidationError({"exam": "현재 테넌트의 시험만 사용할 수 있습니다."})
        copy_result = ensure_regular_exam_owns_structure(exam)
        owner_exam = resolve_structure_exam(exam)
        assert_template_editable(owner_exam)
        return owner_exam, copy_result

    def perform_create(self, serializer):
        exam: Exam = serializer.validated_data["exam"]
        owner_exam, copy_result = self._validate_exam_scope(exam)
        answers = serializer.validated_data["answers"]
        if copy_result.question_id_map:
            answers = remap_answer_keys(answers, copy_result.question_id_map)
        previous = AnswerKey.objects.filter(exam=owner_exam).values_list("answers", flat=True).first()
        validate_key_edit(owner_exam.tenant, previous, answers)
        answer_key, _ = AnswerKey.objects.update_or_create(
            exam=owner_exam,
            defaults={"answers": answers},
        )
        serializer.instance = answer_key
        if previous != answers:
            self._changed_answer_owner_id = owner_exam.id

    def perform_update(self, serializer):
        exam = serializer.validated_data.get("exam") or serializer.instance.exam
        owner_exam, copy_result = self._validate_exam_scope(exam)
        if (
            owner_exam.id != serializer.instance.exam_id
            and AnswerKey.objects.filter(exam=owner_exam)
            .exclude(pk=serializer.instance.pk)
            .exists()
        ):
            raise ValidationError({"exam": "answer key already exists for this exam"})
        answers = serializer.validated_data.get("answers")
        previous_answers = serializer.instance.answers
        if answers is not None and copy_result.question_id_map:
            answers = remap_answer_keys(answers, copy_result.question_id_map)
            validate_key_edit(owner_exam.tenant, remap_answer_keys(previous_answers, copy_result.question_id_map), answers)
            serializer.save(exam=owner_exam, answers=answers)
            if previous_answers != answers:
                self._changed_answer_owner_id = owner_exam.id
            return
        if answers is not None:
            validate_key_edit(owner_exam.tenant, previous_answers, answers)
        serializer.save(exam=owner_exam)
        if answers is not None and previous_answers != serializer.instance.answers:
            self._changed_answer_owner_id = owner_exam.id

    def perform_destroy(self, instance):
        self._validate_exam_scope(instance.exam)
        return super().perform_destroy(instance)
