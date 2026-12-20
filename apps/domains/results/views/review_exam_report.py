from django.db import transaction
from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff
from apps.core.services.tenant_access import get_active_membership_role
from apps.domains.results.guards.exam_enrollment_guard import validate_exam_enrollment_readable
from apps.domains.results.models import ReviewExamReportProfile
from apps.domains.results.serializers.review_exam_report import ReviewExamReport, ReviewSettingsInput, ReviewSettingsOutput
from apps.domains.results.services.review_exam_report import report, require_review, settings_state
from apps.domains.results.services.student_result_service import get_my_exam_result_data
from apps.support.results.review_exam_dependencies import regular_exam, report_enrollment
from apps.support.results.student_result_dependencies import get_request_student


class ReviewExamSettingsView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=ReviewSettingsOutput)
    def get(self, request, exam_id):
        require_review(request)
        exam = regular_exam(request.tenant, exam_id)
        return Response(settings_state(exam, ReviewExamReportProfile.objects.filter(exam=exam).first()))

    @extend_schema(request=ReviewSettingsInput, responses=ReviewSettingsOutput)
    @transaction.atomic
    def put(self, request, exam_id):
        require_review(request)
        exam = regular_exam(request.tenant, exam_id, lock=True)
        form = ReviewSettingsInput(data=request.data)
        form.is_valid(raise_exception=True)
        values = form.validated_data
        profile = ReviewExamReportProfile.objects.filter(exam=exam).first()
        current = settings_state(exam, profile)
        labels = {row["id"]: row["label"] for row in values["questions"]}
        if len(values["questions"]) != len(labels):
            return Response({"detail": "중복된 문항이 있습니다."}, status=400)
        if values["version"] != current["version"] or {q["id"] for q in current["questions"]} != labels.keys():
            return Response({"detail": "다른 곳에서 유형이나 문항을 변경했습니다. 최신 설정을 다시 확인해 주세요."}, status=409)
        if not profile:
            profile = ReviewExamReportProfile(exam=exam)
        profile.enabled = values["enabled"]
        profile.question_types = {str(qid): label for qid, label in labels.items() if label.strip()}
        profile.version = current["version"] + 1
        profile.save()
        return Response(settings_state(exam, profile))


class StaffReviewExamReportView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=ReviewExamReport)
    def get(self, request, exam_id, enrollment_id):
        require_review(request)
        exam = regular_exam(request.tenant, exam_id)
        target = report_enrollment(request.tenant, enrollment_id)
        validate_exam_enrollment_readable(exam, target.pk)
        return Response(report(request.tenant, exam, target, student_view=False))


class MyReviewExamReportView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    @extend_schema(responses=ReviewExamReport)
    def get(self, request, exam_id):
        require_review(request)
        if get_active_membership_role(request.user, request.tenant) not in {"student", "parent"}:
            raise PermissionDenied
        if "enrollment_id" in request.query_params or "student_id" in request.query_params:
            raise Http404
        exam = regular_exam(request.tenant, exam_id)
        own = get_my_exam_result_data(request, exam_id, tenant=request.tenant)
        if own.get("student_results_published") is False:
            return Response({"status": "unpublished"})
        if own.get("is_provisional") or own.get("meta_status") == "NOT_SUBMITTED":
            return Response({"status": "ungraded"})
        target = report_enrollment(request.tenant, own["enrollment_id"])
        selected = get_request_student(request)
        if not selected or target.student_id != selected.pk:
            raise Http404
        return Response(report(request.tenant, exam, target, student_view=True))
