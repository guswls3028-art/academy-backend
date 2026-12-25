# PATH: apps/domains/clinic/views/session_views.py
import logging
from datetime import datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, DurationField, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Prefetch, Q, Value
from django.db.models.functions import Cast
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_date
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import serializers

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter

from ..models import Session, SessionParticipant
from ..serializers import (
    ClinicLectureAvailabilitySerializer, ClinicLectureLimitSerializer,
    ClinicSessionBulkCreateSerializer, ClinicSessionSerializer,
)
from ..filters import SessionFilter

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff, is_effective_staff
from apps.api.common.query_params import parse_query_int
from apps.support.clinic.session_dependencies import (
    active_enrolled_lecture_ids_for_student,
    active_students_for_clinic_tenant,
    cancel_pending_clinic_participant_reminders,
    clinic_seat_enrollment_rows,
    get_student_for_clinic_request,
    lectures_for_tenant,
    sections_for_tenant,
    send_clinic_session_reminder,
    unresolve_legacy_booking_links_for_session_delete,
)
from ..services.lifecycle import booking_availability_for_session
from ..services.booking_limits import Conflict

logger = logging.getLogger(__name__)


class ClinicNotificationTeacherSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class ClinicAvailabilitySlotSerializer(serializers.Serializer):
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    start_time = serializers.TimeField(format="%H:%M")
    end_time = serializers.TimeField(format="%H:%M")
    remaining_capacity = serializers.IntegerField(min_value=0)
    lecture_remaining = serializers.DictField(child=serializers.IntegerField(min_value=0), required=False)


class ClinicAvailabilityWindowSerializer(serializers.Serializer):
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    start_time = serializers.TimeField(format="%H:%M")
    end_time = serializers.TimeField(format="%H:%M")


class ClinicSeatEnrollmentSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    lecture_id = serializers.IntegerField()
    enrollment_id = serializers.IntegerField()


class ClinicAvailabilityResponseSerializer(serializers.Serializer):
    eligible_enrollments = ClinicSeatEnrollmentSerializer(many=True, required=False)
    booking_opens_at = serializers.DateTimeField(allow_null=True)
    booking_closes_at = serializers.DateTimeField(allow_null=True)
    booking_window_state = serializers.ChoiceField(choices=("before", "open", "closed"))
    lecture_limits = ClinicLectureLimitSerializer(many=True)
    lecture_availability = ClinicLectureAvailabilitySerializer(many=True)
    booking_mode = serializers.ChoiceField(choices=("fixed_slot", "time_range"))
    interval_minutes = serializers.ChoiceField(choices=(30, 60))
    max_stay_minutes = serializers.IntegerField(min_value=30)
    window = ClinicAvailabilityWindowSerializer()
    slots = ClinicAvailabilitySlotSerializer(many=True)


# ============================================================
# Session
# ============================================================
class ClinicSessionReminderResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField(required=False)
    status = serializers.CharField()
    attempted = serializers.IntegerField(required=False)
    sent = serializers.IntegerField(required=False)
    skipped = serializers.IntegerField(required=False)
    deduplicated = serializers.IntegerField(required=False)
    detail = serializers.CharField(required=False)
    message = serializers.CharField(required=False)


class SessionViewSet(viewsets.ModelViewSet):
    """
    ✅ 클리닉 세션 CRUD
    - 예약 페이지 / 운영 페이지 공용
    - 모든 participant 통계는 BACKEND 단일진실
    """

    permission_classes = [IsAuthenticated]
    serializer_class = ClinicSessionSerializer

    def get_permissions(self):
        staff_only_actions = {
            "create",
            "update",
            "partial_update",
            "destroy",
            "bulk_create",
            "notification_teachers",
            "send_reminder",
            "tree",
        }
        if self.action in staff_only_actions:
            return [IsAuthenticated(), TenantResolvedAndStaff()]
        return [IsAuthenticated(), TenantResolvedAndMember()]

    @extend_schema(
        description="현재 학원에서 클리닉 예약 알림을 받을 수 있는 담당 교직원을 반환합니다.",
        responses=ClinicNotificationTeacherSerializer(many=True),
    )
    @action(detail=False, methods=["get"], url_path="notification-teachers", pagination_class=None, filter_backends=[])
    def notification_teachers(self, request):
        from ..contracts import clinic_notification_teachers, teacher_mobile

        teachers = clinic_notification_teachers(request.tenant.pk).only("id", "name", "phone")
        return Response([
            {"id": teacher.pk, "name": teacher.name or f"교직원 {teacher.pk}"}
            for teacher in teachers if teacher_mobile(teacher)
        ])

    @staticmethod
    def _booking_policy_signature(tenant):
        return (
            tenant.clinic_booking_mode,
            tenant.clinic_booking_interval_minutes,
            tenant.clinic_booking_max_stay_minutes,
            tenant.clinic_allow_multi_slot_booking_default,
        )

    def _lock_current_booking_policy(self, tenant, expected_signature):
        locked_tenant = tenant.__class__.objects.select_for_update(no_key=True).get(
            pk=tenant.pk
        )
        if self._booking_policy_signature(locked_tenant) != expected_signature:
            raise serializers.ValidationError({
                "booking_policy": (
                    "클리닉 예약 정책이 변경되었습니다. 화면을 새로고침한 뒤 다시 시도해 주세요."
                )
            })
        return locked_tenant

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = SessionFilter
    search_fields = ["location"]
    ordering_fields = ["date", "start_time", "created_at", "id"]
    ordering = ["-date", "-start_time", "-id"]

    @staticmethod
    def _booking_capacity_prefetch(tenant):
        return Prefetch(
            "participants",
            queryset=SessionParticipant.objects.filter(
                Q(
                    session__booking_mode="time_range",
                    status__in=(
                        SessionParticipant.Status.PENDING,
                        SessionParticipant.Status.BOOKED,
                        SessionParticipant.Status.ATTENDED,
                    ),
                ) | Q(
                    session__booking_mode="fixed_slot",
                    session__lecture_limits__isnull=False,
                    status__in=(SessionParticipant.Status.PENDING, SessionParticipant.Status.BOOKED),
                ),
                tenant=tenant,
            ).only("session_id", "seat_lecture_id", "booking_start_time", "booking_end_time"),
            to_attr="booking_capacity_participants",
        )

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다. (호스트 또는 X-Tenant-Code 확인)"}
            )
        qs = (
            Session.objects
            .filter(tenant=tenant)
            .prefetch_related("target_lectures", self._booking_capacity_prefetch(tenant))
            .annotate(
                participant_count=Count("participants", distinct=True),
                booked_count=Count(
                    "participants",
                    filter=Q(
                        participants__status__in=[
                            SessionParticipant.Status.BOOKED,
                            SessionParticipant.Status.PENDING,
                        ]
                    ),
                    distinct=True,
                ),
                pending_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.PENDING),
                    distinct=True,
                ),
                booked_confirmed_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.BOOKED),
                    distinct=True,
                ),
                attended_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.ATTENDED),
                    distinct=True,
                ),
                no_show_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.NO_SHOW),
                    distinct=True,
                ),
                cancelled_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.CANCELLED),
                    distinct=True,
                ),
                auto_count=Count(
                    "participants",
                    filter=Q(participants__source=SessionParticipant.Source.AUTO),
                    distinct=True,
                ),
                manual_count=Count(
                    "participants",
                    filter=Q(participants__source=SessionParticipant.Source.MANUAL),
                    distinct=True,
                ),
            )
        )

        if self.action == "list":
            qs = qs.select_related("section")

        # 학생 조회 시: 본인 조건에 맞는 세션만 노출
        student = get_student_for_clinic_request(self.request)
        if not student and not is_effective_staff(self.request.user, tenant):
            return qs.none()
        if student:
            # 학년 필터: 학년 미설정 학생은 제한 없는 세션만
            if student.grade:
                qs = qs.filter(Q(target_grade__isnull=True) | Q(target_grade=student.grade))
            else:
                qs = qs.filter(target_grade__isnull=True)
            # 학교유형 필터: 미설정 시 제한 없는 세션만
            _no_school_restrict = Q(target_school_type__isnull=True) | Q(target_school_type="")
            if student.school_type:
                qs = qs.filter(_no_school_restrict | Q(target_school_type=student.school_type))
            else:
                qs = qs.filter(_no_school_restrict)
            # 강의 필터: 수강 중인 강의가 대상에 포함되거나 대상 강의가 비어있는 경우
            enrolled_lecture_ids = active_enrolled_lecture_ids_for_student(
                tenant, student,
            )
            if enrolled_lecture_ids:
                qs = qs.filter(
                    Q(target_lectures__isnull=True) | Q(target_lectures__id__in=enrolled_lecture_ids)
                ).distinct()
            else:
                qs = qs.none()

            if self.action == "list":
                now = timezone.localtime().replace(tzinfo=None)
                since_midnight = now - datetime.combine(now.date(), time.min)
                elapsed = (Value(now.date()) - F("date")) + Value(since_midnight) - (F("start_time") - Value(time.min))
                qs = qs.alias(
                    student_slot_duration=ExpressionWrapper(
                        Cast("duration_minutes", IntegerField()) * Value(timedelta(minutes=1)), output_field=DurationField(),
                    ),
                ).filter(Q(date__gt=now.date()) | Q(student_slot_duration__gt=elapsed))

        return qs

    def perform_create(self, serializer):
        """
        ✅ created_by 자동 기록 (운영/감사 기준). 미인증 시 None
        ✅ 멀티테넌트: tenant 없으면 400 (RDS→Aurora 격리 준비)
        ✅ 동일 날짜/시간/장소 중복 생성 시 400 (UniqueConstraint)
        """
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다. (호스트 또는 X-Tenant-Code 확인)"}
            )
        expected_signature = self._booking_policy_signature(tenant)
        with transaction.atomic():
            tenant = self._lock_current_booking_policy(tenant, expected_signature)
            self.request.tenant = tenant
            current_serializer = self.get_serializer(data=self.request.data)
            current_serializer.is_valid(raise_exception=True)
            created_by = self.request.user if self.request.user.is_authenticated else None
            save_kwargs = {
                "tenant": tenant,
                "created_by": created_by,
            }
            effective_booking_mode = current_serializer.validated_data.get(
                "booking_mode",
                tenant.clinic_booking_mode,
            )
            if "allow_multi_slot_booking" not in current_serializer.validated_data:
                save_kwargs["allow_multi_slot_booking"] = (
                    False
                    if effective_booking_mode == "time_range"
                    else bool(tenant.clinic_allow_multi_slot_booking_default)
                )
            if "booking_mode" not in current_serializer.validated_data:
                save_kwargs["booking_mode"] = tenant.clinic_booking_mode
            if "booking_interval_minutes" not in current_serializer.validated_data:
                save_kwargs["booking_interval_minutes"] = tenant.clinic_booking_interval_minutes
            if "booking_max_stay_minutes" not in current_serializer.validated_data:
                save_kwargs["booking_max_stay_minutes"] = tenant.clinic_booking_max_stay_minutes
            try:
                current_serializer.save(**save_kwargs)
            except IntegrityError as e:
                err_str = str(e)
                if "uniq_clinic_session_per_tenant_time_loc" in err_str:
                    raise serializers.ValidationError(
                        {"non_field_errors": "같은 날짜·시간·장소·학년의 클리닉이 이미 있습니다. 다른 시간, 장소, 또는 학년을 선택해주세요."}
                    )
                raise
            serializer.instance = current_serializer.instance

    def perform_update(self, serializer):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다. (호스트 또는 X-Tenant-Code 확인)"}
            )
        expected_signature = self._booking_policy_signature(tenant)
        expected_updated_at = serializer.instance.updated_at
        with transaction.atomic():
            tenant = self._lock_current_booking_policy(tenant, expected_signature)
            locked_session = Session.objects.select_for_update().get(
                pk=serializer.instance.pk,
                tenant=tenant,
            )
            if locked_session.updated_at != expected_updated_at:
                if "expected_updated_at" in self.request.data:
                    raise Conflict("회차 설정이 바뀌었습니다. 새로고침 후 다시 확인해 주세요.")
                raise serializers.ValidationError({
                    "session": "클리닉 일정이 변경되었습니다. 화면을 새로고침한 뒤 다시 시도해 주세요."
                })
            self.request.tenant = tenant
            current_serializer = self.get_serializer(
                locked_session,
                data=self.request.data,
                partial=self.request.method == "PATCH",
            )
            current_serializer.is_valid(raise_exception=True)
            updated_session = current_serializer.save()
            serializer.instance = self.get_queryset().get(pk=updated_session.pk)

    def perform_destroy(self, instance):
        """
        세션 삭제. ClinicLink 해소는 시험/과제 통과에 의해 결정되므로
        세션 삭제 시 해소 상태를 건드리지 않음.
        단, BOOKING_LEGACY 해소만 되돌림 (레거시 호환).

        2026-05-30: cascade delete 직전 active SessionParticipant 들에게
        clinic_cancelled 알림을 발화한다. 이전에는 세션 삭제 시 cascade 로
        participant 가 사라지면서 학생/학부모에게 통지 없이 사라지는 사고가
        있었다. _status_notification(CANCELLED) 와 같은 envelope 을 사용 —
        4종 ITEM_LIST 봉투 SSOT 따름.
        """
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다. (호스트 또는 X-Tenant-Code 확인)"}
            )

        # cascade 전 active participant 들을 미리 capture (delete 후엔 식별 불가)
        from apps.domains.clinic.services.lifecycle import _status_notification
        from apps.domains.clinic.views.participant_views import _send_clinic_notification

        notifications: list[tuple] = []
        session_id = instance.pk
        with transaction.atomic():
            locked_session = Session.objects.select_for_update().get(
                pk=session_id,
                tenant=tenant,
            )
            participants = list(
                SessionParticipant.objects.select_for_update(of=("self",))
                .select_related("student", "session")
                .filter(tenant=tenant, session=locked_session)
                .order_by("id")
            )
            for participant in participants:
                cancel_pending_clinic_participant_reminders(
                    tenant_id=tenant.id,
                    participant_id=participant.id,
                )
                if participant.status in (
                    SessionParticipant.Status.PENDING,
                    SessionParticipant.Status.BOOKED,
                ):
                    event = _status_notification(
                        participant,
                        SessionParticipant.Status.CANCELLED,
                        actor=getattr(self.request, "user", None),
                    )
                    if event is not None and event.student is not None:
                        notifications.append((event.student, event.trigger, dict(event.context)))
            # 레거시 예약 기반 해소만 되돌림. 실제 pass 기반 해소는 유지.
            # 범위 제한은 support boundary 내부에서 target_lectures 기준으로 적용.
            unresolve_legacy_booking_links_for_session_delete(
                tenant=tenant,
                session=locked_session,
            )
            locked_session.delete()

            # commit 후에 발송 — DB 일관성 보장 + 실패해도 삭제 자체는 완료.
            def _dispatch_clinic_cancelled():
                for student, trigger, context in notifications:
                    try:
                        _send_clinic_notification(
                            tenant=tenant,
                            student=student,
                            trigger=trigger,
                            context=context,
                        )
                    except Exception:
                        logger.exception(
                            "session destroy clinic_cancelled dispatch failed | "
                            "tenant=%s session=%s student=%s",
                            getattr(tenant, "id", "?"), session_id,
                            getattr(student, "id", "?"),
                        )

            transaction.on_commit(_dispatch_clinic_cancelled)

    def retrieve(self, request, *args, **kwargs):
        """단일 세션 조회 시 직렬화 오류 방지 (annotate 필드 누락 등)."""
        try:
            return super().retrieve(request, *args, **kwargs)
        except (Http404, APIException):
            raise
        except Exception:
            logger.exception("ClinicSessionViewSet.retrieve failed")
            return Response(
                {"detail": "세션 조회 중 오류가 발생했습니다."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @extend_schema(request=None, responses={200: ClinicSessionReminderResponseSerializer, 409: ClinicSessionReminderResponseSerializer})
    @action(detail=True, methods=["post"])
    def send_reminder(self, request, pk=None):
        """
        POST /clinic/sessions/{id}/send_reminder/
        - 세션 참가자 리마인더 발송
        """
        session = self.get_object()
        result = send_clinic_session_reminder(session_id=session.id)
        if result.get("status") == "not_found":
            return Response(result, status=status.HTTP_404_NOT_FOUND)
        if result.get("status") == "booking_closed":
            return Response(result, status=status.HTTP_409_CONFLICT)
        return Response({"ok": True, **result})

    # ------------------------------------------------------------
    # 운영 페이지 좌측 트리 전용 API
    # ------------------------------------------------------------
    @extend_schema(
        parameters=[
            OpenApiParameter("year", OpenApiTypes.INT, required=False),
            OpenApiParameter("month", OpenApiTypes.INT, required=False),
            OpenApiParameter("date_from", OpenApiTypes.DATE, required=False),
            OpenApiParameter("date_to", OpenApiTypes.DATE, required=False),
        ]
    )
    @action(detail=False, methods=["get"])
    def tree(self, request):
        """
        GET /clinic/sessions/tree/?year=YYYY&month=MM
        GET /clinic/sessions/tree/?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD
        - 운영 페이지 좌측 트리 전용
        - 날짜 범위 모드는 이전 주 복사처럼 월 경계를 건너는 최대 31일 조회용
        - serializer 우회 (UI 최적화 목적)
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다. (호스트 또는 X-Tenant-Code 확인)"}
            )

        raw_year = request.query_params.get("year")
        raw_month = request.query_params.get("month")
        raw_date_from = request.query_params.get("date_from")
        raw_date_to = request.query_params.get("date_to")
        uses_month = raw_year is not None or raw_month is not None
        uses_range = raw_date_from is not None or raw_date_to is not None

        if uses_range:
            try:
                date_from = parse_date(raw_date_from or "")
                date_to = parse_date(raw_date_to or "")
            except ValueError:
                date_from = date_to = None
            if (
                uses_month
                or date_from is None
                or date_to is None
                or date_from > date_to
                or (date_to - date_from).days > 30
            ):
                return Response(
                    {
                        "detail": (
                            "date_from and date_to must be a valid inclusive range "
                            "of at most 31 days and cannot be combined with year/month"
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            date_filter = {"date__range": (date_from, date_to)}
        else:
            year = parse_query_int(
                request.query_params, "year", min_value=1900, max_value=9999
            )
            month = parse_query_int(
                request.query_params, "month", min_value=1, max_value=12
            )
            if not year or not month:
                return Response(
                    {"detail": "year and month are required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            date_filter = {"date__year": year, "date__month": month}

        raw_section = request.query_params.get("section")
        section_id = (
            None
            if raw_section == "unassigned"
            else parse_query_int(request.query_params, "section", min_value=1)
        )

        qs = (
            Session.objects
            .filter(
                tenant=tenant,
                **date_filter,
            )
            .select_related("section")
            .prefetch_related("target_lectures", self._booking_capacity_prefetch(tenant))
            .annotate(
                participant_count=Count("participants"),
                booked_count=Count(
                    "participants",
                    filter=Q(
                        participants__status__in=[
                            SessionParticipant.Status.BOOKED,
                            SessionParticipant.Status.PENDING,
                        ]
                    ),
                ),
                pending_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.PENDING),
                ),
                booked_confirmed_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.BOOKED),
                ),
                no_show_count=Count(
                    "participants",
                    filter=Q(participants__status=SessionParticipant.Status.NO_SHOW),
                ),
                _has_target_lectures=Exists(
                    Session.target_lectures.through.objects.filter(session_id=OuterRef("pk"))
                ),
            )
            .order_by("date", "start_time", "id")
        )

        if raw_section == "unassigned":
            qs = qs.filter(section__isnull=True)
        elif section_id is not None:
            qs = qs.filter(section_id=section_id)

        capacity_serializer = self.get_serializer()
        data = [
            {
                "id": s.id,
                "title": s.title or "",
                "date": s.date,
                "start_time": s.start_time,
                "location": s.location,
                "target_grade": s.target_grade,
                "target_school_type": s.target_school_type,
                "target_lecture_ids": sorted(lecture.id for lecture in s.target_lectures.all()),
                "has_target_lectures": s._has_target_lectures,
                "duration_minutes": s.duration_minutes,
                "participant_count": s.participant_count,
                "booked_count": s.booked_count,
                "pending_count": s.pending_count,
                "booked_confirmed_count": s.booked_confirmed_count,
                "no_show_count": s.no_show_count,
                "max_participants": getattr(s, "max_participants", None),
                "section": s.section_id,
                "section_label": s.section.label if s.section_id else None,
                "section_type": s.section.section_type if s.section_id else None,
                "allow_time_preference": s.allow_time_preference,
                "allow_multi_slot_booking": s.allow_multi_slot_booking,
                "notification_teacher_id": s.notification_teacher_id,
                "booking_mode": s.booking_mode,
                "booking_interval_minutes": s.booking_interval_minutes,
                "booking_max_stay_minutes": s.booking_max_stay_minutes,
                "is_full": capacity_serializer.get_is_full(s),
                "available_slots": capacity_serializer.get_available_slots(s),
                "updated_at": s.updated_at,
                **capacity_serializer.booking_details(s),
            }
            for s in qs
        ]

        return Response(data)

    @action(detail=False, methods=["get"])
    def locations(self, request):
        """
        GET /clinic/sessions/locations/
        - 클리닉 생성 시 장소 불러오기용: 사용된 장소(룸) 목록
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response([])
        qs = (
            Session.objects
            .filter(tenant=tenant)
            .values_list("location", flat=True)
            .distinct()
            .order_by("location")
        )
        return Response([x for x in qs if x])

    @extend_schema(
        parameters=[
            OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH),
            OpenApiParameter("student_id", OpenApiTypes.INT, description="교직원이 선택한 학생의 수강별 잔여석"),
            OpenApiParameter("student_ids", OpenApiTypes.STR, description="교직원용 수강 목록. 쉼표로 구분한 학생 ID 최대 100개"),
        ],
        responses={200: ClinicAvailabilityResponseSerializer},
    )
    @action(detail=True, methods=["get"])
    def availability(self, request, pk=None):
        session = self.get_object()
        enrollments = self.get_serializer().seat_enrollments if session.lecture_limits else None
        selected = {"student_id", "student_ids"} & request.query_params.keys()
        eligible = None
        if selected:
            if not is_effective_staff(request.user, request.tenant):
                raise PermissionDenied()
            if len(selected) > 1:
                raise serializers.ValidationError({"student_ids": "학생 한 명 또는 목록 중 하나만 지정해 주세요."})
            key = selected.pop()
            ids = serializers.ListField(
                child=serializers.IntegerField(min_value=1, max_value=2**63 - 1),
                min_length=1, max_length=100 if key == "student_ids" else 1,
            ).run_validation(request.query_params[key].split(","))
            students = list(active_students_for_clinic_tenant(request.tenant).filter(
                pk__in=set(ids),
            ).only("pk", "grade", "school_type"))
            if len(students) != len(set(ids)):
                raise Http404
            students = [
                student for student in students
                if (not session.target_grade or session.target_grade == student.grade)
                and (not session.target_school_type or session.target_school_type == student.school_type)
            ]
            target_ids = {lecture.id for lecture in session.target_lectures.all() if lecture.tenant_id == request.tenant.pk}
            seats = {row["lecture_id"] for row in session.lecture_limits or []}
            rows = clinic_seat_enrollment_rows(request.tenant, students).filter(
                lecture_id__in=target_ids & seats,
            ).order_by("student_id", "lecture_id").values("student_id", "lecture_id", enrollment_id=F("id"))
            if key == "student_id":
                enrollments = {row["lecture_id"]: row["enrollment_id"] for row in rows}
            else:
                eligible = list(rows)
        data = booking_availability_for_session(tenant=request.tenant, session=session, enrollments=enrollments)
        if eligible is not None:
            data["eligible_enrollments"] = eligible
        return Response(data)

    @extend_schema(request=ClinicSessionBulkCreateSerializer)
    @action(detail=False, methods=["post"], url_path="bulk-create")
    def bulk_create(self, request, *args, **kwargs):
        """
        POST /clinic/sessions/bulk-create/
        반복 클리닉 세션 일괄 생성 (최대 20일)
        - 과거 날짜는 건너뜀
        - IntegrityError(중복)는 건너뜀
        - tenant는 request.tenant에서 강제 설정
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            raise serializers.ValidationError(
                {"tenant": "테넌트 컨텍스트가 필요합니다."}
            )

        expected_signature = self._booking_policy_signature(tenant)
        with transaction.atomic():
            tenant = self._lock_current_booking_policy(tenant, expected_signature)
            request.tenant = tenant
            return self._bulk_create_with_locked_policy(request, tenant)

    def _bulk_create_with_locked_policy(self, request, tenant):
        ser = ClinicSessionBulkCreateSerializer(
            data=request.data,
            context={"request": request},
        )
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        dates = data.pop("dates")
        target_lecture_ids = data.pop("target_lecture_ids")
        section_id = data.pop("section_id", None)
        allow_multi_slot_booking = data.pop(
            "allow_multi_slot_booking",
            bool(tenant.clinic_allow_multi_slot_booking_default),
        )
        booking_mode = data.pop("booking_mode", tenant.clinic_booking_mode)
        booking_interval_minutes = data.pop(
            "booking_interval_minutes",
            tenant.clinic_booking_interval_minutes,
        )
        booking_max_stay_minutes = data.pop(
            "booking_max_stay_minutes",
            tenant.clinic_booking_max_stay_minutes,
        )
        if booking_mode == "time_range" and "allow_multi_slot_booking" not in request.data:
            allow_multi_slot_booking = False
        if booking_mode == "time_range" and len(dates) > 1:
            raise serializers.ValidationError(
                {"dates": "시간 범위 방식은 한 날짜씩 생성해 주세요."}
            )
        today = timezone.localdate()

        # Validate section belongs to this tenant
        section_obj = None
        if section_id:
            section_obj = sections_for_tenant(tenant).filter(id=section_id).first()
            if not section_obj:
                return Response(
                    {"detail": "선택한 반이 유효하지 않습니다."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Validate target_lecture_ids belong to this tenant
        if target_lecture_ids:
            valid_count = lectures_for_tenant(tenant).filter(id__in=target_lecture_ids).count()
            if valid_count != len(target_lecture_ids):
                return Response(
                    {"detail": "선택한 강의가 유효하지 않습니다."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        created_by = request.user if request.user.is_authenticated else None

        created = []
        skipped = []

        for d in dates:
            # Skip past dates
            if d < today:
                skipped.append({"date": str(d), "reason": "past_date"})
                continue

            try:
                with transaction.atomic():
                    session = Session.objects.create(
                        tenant=tenant,
                        title=data.get("title", ""),
                        date=d,
                        start_time=data["start_time"],
                        duration_minutes=data["duration_minutes"],
                        location=data["location"],
                        max_participants=data["max_participants"],
                        booking_opens_at=data.get("booking_opens_at"),
                        booking_closes_at=data.get("booking_closes_at"),
                        lecture_limits=data.get("lecture_limits") or None,
                        target_grade=data.get("target_grade"),
                        target_school_type=data.get("target_school_type"),
                        section=section_obj,
                        allow_multi_slot_booking=allow_multi_slot_booking,
                        booking_mode=booking_mode,
                        booking_interval_minutes=booking_interval_minutes,
                        booking_max_stay_minutes=booking_max_stay_minutes,
                        created_by=created_by,
                        notification_teacher_id=data.get("notification_teacher_id"),
                    )
                    if target_lecture_ids:
                        session.target_lectures.set(target_lecture_ids)
                    created.append({"date": str(d), "id": session.id})
            except IntegrityError:
                skipped.append({"date": str(d), "reason": "duplicate"})

        return Response(
            {
                "created": created,
                "skipped": skipped,
                "created_count": len(created),
                "skipped_count": len(skipped),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
