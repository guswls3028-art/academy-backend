"""Preview and apply a display scale without recalculating stored grades."""

import json

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare, salted_hmac
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember
from apps.domains.homework_results.models import Homework, HomeworkScore
from apps.domains.homework_results.serializers.grade_scale import (
    HomeworkGradeScaleApplySerializer,
    HomeworkGradeScaleDraftSerializer,
    HomeworkGradeScalePreviewSerializer,
    HomeworkGradeScaleSerializer,
)
from apps.support.homework_results.grade_scale import grade_label, gradeable_score, homework_grade_scale
from apps.support.homework_results.homework_view_dependencies import get_teacher_or_admin_permission
from apps.support.results.progress_read_dependencies import lock_score_edit_scope_for_session


def _version(*values):
    return salted_hmac(
        "homework.grade_scale", json.dumps(values, sort_keys=True), algorithm="sha256",
    ).hexdigest()


def _settings(homework):
    scale = homework_grade_scale(homework)
    return {
        "scale": scale,
        "version": _version(
            homework.tenant_id, homework.session_id, homework.pk, homework.updated_at.isoformat(),
            homework.default_max_score, scale,
        ),
    }


def _preview(homework, current, proposed, *, lock=False):
    maximum = homework.default_max_score
    # Historical scores remain visible on student reports after unassignment.
    scores = HomeworkScore.objects.filter(
        homework=homework, session_id=homework.session_id, attempt_index=1,
        enrollment__tenant_id=homework.tenant_id, enrollment__student__tenant_id=homework.tenant_id,
        enrollment__lecture_id=homework.session.lecture_id, score__isnull=False,
    ).order_by("pk")
    if lock:
        scores = scores.select_for_update(of=("self",), no_key=True)
    changed, unchanged, inputs = [], [], []
    changed_count = 0
    for pk, score, status in scores.values_list("pk", "score", "meta__status"):
        if not gradeable_score(score, maximum, status):
            continue
        inputs.append((pk, score))
        before = grade_label(current["scale"], score, maximum)
        after = grade_label(proposed, score, maximum)
        bucket = unchanged if before == after else changed
        if before != after:
            changed_count += 1
        if len(bucket) < 5:
            bucket.append({"score": score, "max_score": maximum, "before": before, "after": after})
    return {
        "graded_count": len(inputs),
        "changed_count": changed_count,
        "examples": (changed + unchanged)[:5],
        "preview_version": _version(current["version"], proposed, inputs),
    }


class HomeworkGradeScaleView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember, get_teacher_or_admin_permission()]

    def _homework(self, request, homework_id, *, lock=False):
        available = Homework.objects.filter(
            tenant=request.tenant,
            session__lecture__tenant=request.tenant,
            session__lecture__is_system=False,
            homework_type=Homework.HomeworkType.REGULAR,
        ).exclude(meta__removed_from_session_at__isnull=False).select_related("session")
        homework = get_object_or_404(available, pk=homework_id)
        if lock:
            lock_score_edit_scope_for_session(session_id=homework.session_id, tenant=request.tenant)
            homework = get_object_or_404(
                available.select_for_update(of=("self",)), pk=homework_id, session_id=homework.session_id,
            )
        if homework.grading_mode != Homework.GradingMode.SCORE:
            raise ValidationError({"detail": "점수형 과제만 평가 척도를 설정할 수 있습니다."})
        if homework.meta is not None and not isinstance(homework.meta, dict):
            raise ValidationError({"detail": "과제 메타데이터를 확인해 주세요."})
        return homework

    @extend_schema(responses=HomeworkGradeScaleSerializer)
    def get(self, request, homework_id):
        return Response(_settings(self._homework(request, homework_id)))

    @extend_schema(request=HomeworkGradeScaleDraftSerializer, responses=HomeworkGradeScalePreviewSerializer)
    def post(self, request, homework_id):
        return self._change(request, homework_id, apply=False)

    @extend_schema(request=HomeworkGradeScaleApplySerializer, responses=HomeworkGradeScaleSerializer)
    @transaction.atomic
    def put(self, request, homework_id):
        return self._change(request, homework_id, apply=True)

    def _change(self, request, homework_id, *, apply):
        serializer = HomeworkGradeScaleApplySerializer if apply else HomeworkGradeScaleDraftSerializer
        draft = serializer(data=request.data)
        draft.is_valid(raise_exception=True)
        data = draft.validated_data
        homework = self._homework(request, homework_id, lock=apply)
        current = _settings(homework)
        if not constant_time_compare(current["version"], data["expected_version"]):
            return Response({"detail": "과제 설정이 변경됐습니다. 새로고침 후 다시 확인해 주세요."}, status=409)
        proposed = data["scale"]
        preview = _preview(homework, current, proposed, lock=apply)
        if not apply:
            return Response(preview)
        if not constant_time_compare(preview["preview_version"], data["preview_version"]):
            return Response({"detail": "척도나 점수가 달라졌습니다. 미리보기를 다시 확인해 주세요."}, status=409)
        if proposed == current["scale"]:
            return Response(current)
        meta = dict(homework.meta or {})
        if proposed is None:
            meta.pop("grade_scale", None)
        else:
            meta["grade_scale"] = proposed
        homework.meta = meta
        homework.save(update_fields=["meta", "updated_at"])
        return Response(_settings(homework))
