from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiTypes, extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import TenantMembership
from apps.core.models.user import user_display_username
from apps.domains.results.models.weekly_guide import WeeklyGuideGrant, WeeklyGuidePublication
from apps.domains.results.services.weekly_guide import COMMON_FIELDS, DIMENSIONS, guide_state, save_guide
from apps.domains.results.services.weekly_guide_access import require_guide_access, weekly_guide_enabled
from apps.support.messaging.weekly_guides import confirm_guide, preview_guide
from apps.support.results.parent_comment_dependencies import Session, get_request_student, is_request_parent
from apps.support.results.weekly_guide_dependencies import visible_students
from apps.support.results.weekly_guide_publication import publication_allowed


class CommonSerializer(serializers.Serializer):
    def get_fields(self):
        return {key: serializers.CharField(max_length=400, allow_blank=True) for key in COMMON_FIELDS}


class GuideStudentSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField(min_value=1)
    completion_percent = serializers.IntegerField(min_value=0, max_value=100, allow_null=True)
    exam_feedback = serializers.CharField(max_length=400, allow_blank=True, required=False)
    homework_feedback = serializers.CharField(max_length=400, allow_blank=True, required=False)
    dimensions = serializers.DictField(child=serializers.IntegerField(min_value=0, max_value=100), required=False)

    def validate_dimensions(self, value):
        if set(value).difference(DIMENSIONS):
            raise serializers.ValidationError("지원하는 분석 영역을 선택해 주세요.")
        return value


class GuideWriteSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    common = CommonSerializer()
    students = GuideStudentSerializer(many=True, max_length=1000)


class PreviewSerializer(serializers.Serializer):
    enrollment_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=100)

    def validate_enrollment_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("동일 학생을 한 번만 선택해 주세요.")
        return value


class ConfirmSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=5000)


class GrantSerializer(serializers.Serializer):
    membership_id = serializers.IntegerField(min_value=1)
    granted = serializers.BooleanField()


class GuideViewBase(APIView):
    permission_classes = [IsAuthenticated]

    def context(self, request, session_id, *, lock=False):
        tenant = getattr(request, "tenant", None)
        if not weekly_guide_enabled(tenant):
            raise NotFound()
        sessions = Session.objects.select_related("lecture")
        if lock:
            sessions = sessions.select_for_update(of=("self",))
        session = get_object_or_404(
            sessions.exclude(section__section_type="CLINIC"),
            pk=session_id,
            lecture__tenant=tenant,
            lecture__is_active=True,
            lecture__is_system=False,
            session_type=Session.SessionType.REGULAR,
        )
        membership = require_guide_access(request, session)
        schedule = request.query_params.get("schedule")
        if schedule is not None:
            if not schedule.isascii() or not schedule.isdigit() or len(schedule) > 19 or int(schedule) > 2**63 - 1:
                raise serializers.ValidationError("현재 차시의 수업일을 선택해 주세요.")
            schedule = int(schedule)
        return tenant, session, membership, schedule


@extend_schema_view(
    get=extend_schema(responses=OpenApiTypes.OBJECT),
    put=extend_schema(request=GuideWriteSerializer, responses=OpenApiTypes.OBJECT),
)
class WeeklyGuideView(GuideViewBase):
    def get(self, request, session_id):
        tenant, session, membership, schedule = self.context(request, session_id)
        return Response(guide_state(tenant, session, schedule, can_manage_grants=membership.role in ("owner", "admin")))

    @transaction.atomic
    def put(self, request, session_id):
        tenant, session, membership, schedule = self.context(request, session_id, lock=True)
        serializer = GuideWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        save_guide(tenant, session, schedule, serializer.validated_data)
        return Response(guide_state(tenant, session, schedule, can_manage_grants=membership.role in ("owner", "admin")))


class WeeklyGuidePreviewView(GuideViewBase):
    @extend_schema(request=PreviewSerializer, responses=OpenApiTypes.OBJECT)
    def post(self, request, session_id):
        tenant, session, _, schedule = self.context(request, session_id)
        serializer = PreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            preview_guide(tenant, session, schedule, serializer.validated_data["enrollment_ids"], request.user.pk)
        )


class ParentWeeklyGuideView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, session_id):
        tenant = getattr(request, "tenant", None)
        if not weekly_guide_enabled(tenant):
            raise NotFound()
        if not is_request_parent(request):
            raise PermissionDenied("학부모 전용 안내입니다.")
        student = get_request_student(request)
        session = get_object_or_404(
            Session.objects.select_related("lecture").exclude(section__section_type="CLINIC"),
            pk=session_id,
            lecture__tenant=tenant,
            lecture__is_system=False,
            lecture__is_active=True,
            session_type=Session.SessionType.REGULAR,
        )
        enrollment = get_object_or_404(visible_students(tenant, session, None), student=student)
        published = (
            WeeklyGuidePublication.objects.filter(dispatch__session=session, enrollment=enrollment)
            .select_related("dispatch")
            .order_by("-dispatch__created_at", "-pk")
            .first()
        )
        if not published or (published.compact_parent_user_id and published.compact_parent_user_id != request.user.pk):
            raise NotFound("확정된 안내문이 없습니다.")
        if not publication_allowed(tenant, enrollment, published):
            raise NotFound("평가 공개 범위가 변경되어 안내문을 열 수 없습니다.")
        return Response(
            {
                "session_id": session.pk,
                "lecture_title": session.lecture.title,
                "session_title": session.display_label,
                "student_id": student.pk,
                "student_name": student.name,
                "published_at": published.dispatch.created_at,
                "body": published.body,
            }
        )


class WeeklyGuideConfirmView(GuideViewBase):
    @extend_schema(request=ConfirmSerializer, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, session_id):
        tenant, session, _, schedule = self.context(request, session_id, lock=True)
        serializer = ConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(confirm_guide(tenant, session, schedule, serializer.validated_data["token"], request.user.pk))


@extend_schema_view(
    get=extend_schema(responses=OpenApiTypes.OBJECT),
    put=extend_schema(request=GrantSerializer, responses=OpenApiTypes.OBJECT),
)
class WeeklyGuideGrantsView(GuideViewBase):
    def scope(self, request, session_id):
        tenant, session, membership, _ = self.context(request, session_id)
        if membership.role not in ("owner", "admin"):
            raise PermissionDenied("원장 또는 관리자만 강의별 권한을 변경할 수 있습니다.")
        staff = TenantMembership.objects.filter(
            tenant=tenant, role="staff", is_active=True, user__is_active=True
        ).select_related("user")
        return staff, session.lecture

    def members(self, staff, lecture):
        granted = set(
            WeeklyGuideGrant.objects.filter(lecture=lecture, membership__in=staff).values_list(
                "membership_id", flat=True
            )
        )
        return {
            "members": [
                {
                    "membership_id": member.pk,
                    "name": member.user.name or member.user.get_full_name() or user_display_username(member.user),
                    "granted": member.pk in granted,
                }
                for member in staff.order_by("user__name", "id")
            ]
        }

    def get(self, request, session_id):
        return Response(self.members(*self.scope(request, session_id)))

    @transaction.atomic
    def put(self, request, session_id):
        staff, lecture = self.scope(request, session_id)
        serializer = GrantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = get_object_or_404(staff.select_for_update(), pk=serializer.validated_data["membership_id"])
        if serializer.validated_data["granted"]:
            WeeklyGuideGrant.objects.get_or_create(lecture=lecture, membership=member)
        else:
            WeeklyGuideGrant.objects.filter(lecture=lecture, membership=member).delete()
        return Response(self.members(staff, lecture))
