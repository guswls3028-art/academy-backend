"""Manage online access separately from replacing a session's exam roster."""

import json

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.exams.models import Exam, ExamOnlineAccess
from apps.support.exams.online_access import active_exam_targets, exam_attempt_limit, sitting_states
from apps.support.results.grading_dependencies import lock_exam_and_score_edit_scope_for_grading


class ExamOnlineAccessItemSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_id = serializers.IntegerField()
    student_name = serializers.CharField()
    school = serializers.CharField(allow_null=True)
    grade = serializers.IntegerField(allow_null=True)
    online_allowed = serializers.BooleanField()
    next_attempt = serializers.IntegerField()
    version = serializers.CharField()
    can_change = serializers.BooleanField()
    reason = serializers.CharField(allow_null=True)


class ExamOnlineAccessListSerializer(serializers.Serializer):
    items = ExamOnlineAccessItemSerializer(many=True)


class ExamOnlineAccessChangeSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    online_allowed = serializers.BooleanField()
    expected_version = serializers.CharField(max_length=64)

    def to_internal_value(self, data):
        if (
            not isinstance(data, dict)
            or type(data.get("enrollment_id")) is not int
            or type(data.get("online_allowed")) is not bool
        ):
            raise serializers.ValidationError("대상 수강과 온라인 허용 여부를 확인해 주세요.")
        return super().to_internal_value(data)


class ExamOnlineAccessUpdateSerializer(serializers.Serializer):
    items = ExamOnlineAccessChangeSerializer(many=True)

    def validate_items(self, items):
        if len(items) != len({row["enrollment_id"] for row in items}):
            raise serializers.ValidationError("중복된 수강이 있습니다.")
        return items


def _items(tenant, exam):
    rows = active_exam_targets(tenant=tenant, exam=exam).order_by("enrollment_id").values(
        "enrollment_id", "enrollment__student_id", "enrollment__student__name", "enrollment__student__grade",
        "enrollment__student__school_type", "enrollment__student__elementary_school",
        "enrollment__student__middle_school", "enrollment__student__high_school",
    ).distinct()
    students = {}
    for row in rows:
        students.setdefault(row["enrollment__student_id"], row)
    if not students:
        return []
    rules = {
        rule.student_id: rule for rule in ExamOnlineAccess.objects.filter(
            exam=exam, student_id__in=students, student__tenant=tenant,
        )
    }
    counts, pending = sitting_states(tenant=tenant, exam_ids=[exam.pk], student_ids=list(students))
    now = timezone.now()
    items = []
    for student_id, row in students.items():
        key = exam.pk, student_id
        number = 1 + counts.get(key, 0)
        reason = None
        if exam.close_at and now > exam.close_at:
            reason = "응시 기간이 끝났습니다."
        elif key in pending:
            reason = "제출한 답안을 처리 중입니다."
        elif number > exam_attempt_limit(exam):
            reason = "응시 가능 횟수를 모두 사용했습니다."

        rule = rules.get(student_id)
        allowed = not rule or rule.attempt_number != number or rule.online_allowed
        school = {"HIGH": "high_school", "ELEMENTARY": "elementary_school"}.get(
            row["enrollment__student__school_type"], "middle_school",
        )
        version = salted_hmac(
            "exam.online_access",
            json.dumps([
                tenant.pk, exam.pk, student_id, row["enrollment_id"], number, allowed, reason,
                exam.updated_at.isoformat(), exam.allow_retake, exam.max_attempts,
                rule.updated_at.isoformat() if rule else None,
            ]),
            algorithm="sha256",
        ).hexdigest()
        items.append({
            "enrollment_id": row["enrollment_id"], "student_id": student_id,
            "student_name": row["enrollment__student__name"], "grade": row["enrollment__student__grade"],
            "school": row[f"enrollment__student__{school}"] or None,
            "online_allowed": allowed, "next_attempt": number, "version": version,
            "can_change": reason is None, "reason": reason,
        })
    return sorted(items, key=lambda row: (row["student_name"], row["student_id"]))


class ExamOnlineAccessView(APIView):
    permission_classes = [TenantResolvedAndStaff]

    @staticmethod
    def _exam(tenant, exam_id):
        return get_object_or_404(
            Exam, pk=exam_id, tenant=tenant, is_active=True, exam_type=Exam.ExamType.REGULAR,
            source_homework__isnull=True,
        )

    @extend_schema(responses=ExamOnlineAccessListSerializer)
    def get(self, request, exam_id):
        exam = self._exam(request.tenant, exam_id)
        return Response({"items": _items(request.tenant, exam)})

    @extend_schema(request=ExamOnlineAccessUpdateSerializer, responses=ExamOnlineAccessListSerializer)
    @transaction.atomic
    def put(self, request, exam_id):
        serializer = ExamOnlineAccessUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant = request.tenant
        lock_exam_and_score_edit_scope_for_grading(exam_id=exam_id, tenant_id=tenant.pk)
        exam = self._exam(tenant, exam_id)
        current = {row["enrollment_id"]: row for row in _items(tenant, exam)}
        changes = []
        for change in serializer.validated_data["items"]:
            row = current.get(change["enrollment_id"])
            if not row or not row["can_change"] or not constant_time_compare(
                row["version"], change["expected_version"],
            ):
                return Response({
                    "detail": "대상이나 응시 상태가 달라졌습니다. 명단을 새로고침한 후 다시 확인해 주세요.",
                }, status=409)
            if change["online_allowed"] != row["online_allowed"]:
                changes.append(ExamOnlineAccess(
                    exam=exam, student_id=row["student_id"], attempt_number=row["next_attempt"],
                    online_allowed=change["online_allowed"],
                ))
        if changes:
            ExamOnlineAccess.objects.bulk_create(
                changes, update_conflicts=True, unique_fields=["exam", "student"],
                update_fields=["attempt_number", "online_allowed", "updated_at"],
            )
        return Response({"items": _items(tenant, exam)})
