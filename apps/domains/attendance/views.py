# PATH: apps/domains/attendance/views.py

import logging
from uuid import UUID, uuid4

from django.core import signing
from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework.viewsets import ModelViewSet
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from rest_framework.pagination import PageNumberPagination
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from academy.adapters.db.django import repositories_enrollment as enroll_repo
from apps.core.parsing import parse_bool
from apps.api.common.query_params import parse_query_int
from apps.domains.students.ordering import student_name_codepoint_ordering
from .models import Attendance
from .serializers import (
    AttendanceSerializer,
    AttendanceMatrixStudentSerializer,
)
from .filters import AttendanceFilter
from .services import create_attendance_roster
from .services.roster import ensure_session_roster_membership, roster_object_id
from .services.arrival_overview import build_arrival_overview
from apps.support.lectures.schedule_queries import schedule_enrollment_ids, session_work_students

from rest_framework.permissions import IsAuthenticated
from apps.core.permissions import TenantResolvedAndStaff

from apps.support.attendance.view_dependencies import (
    Enrollment,
    ExamEnrollment,
    HomeworkAssignment,
    Session,
    SessionEnrollment,
    compute_clinic_highlight_map,
    deactivate_fees_for_enrollment,
    dispatch_job,
    get_exams_for_session,
)
from apps.support.attendance.learning_todo_eligibility import (
    reconcile_learning_todo_targets,
    reconcile_roster_learning_todo_targets,
)

logger = logging.getLogger(__name__)

BULK_PRESENT_UNDO_SALT = "attendance.bulk-present.undo.v1"
BULK_PRESENT_UNDO_MAX_AGE_SECONDS = 600
ATTENDANCE_STATUS_ORDER = (
    "UNSET",
    "PRESENT",
    "ONLINE",
    "SUPPLEMENT",
    "LATE",
    "EARLY_LEAVE",
    "ABSENT",
    "RUNAWAY",
    "MATERIAL",
    "INACTIVE",
    "SECESSION",
)
ATTENDANCE_ORDERING_FIELDS = {
    "id": "id",
    "name": "enrollment__student__name",
    "status": "_attendance_status_order",
    "not_arrived": "_attendance_not_arrived_order",
    "parent_phone": "enrollment__student__parent_phone",
    "phone": "enrollment__student__phone",
}


def _apply_attendance_ordering(queryset, requested_ordering):
    """Apply one whitelisted, stable ordering before list pagination."""
    raw_ordering = (requested_ordering or "name").strip()
    descending = raw_ordering.startswith("-")
    key = raw_ordering[1:] if descending else raw_ordering
    if key not in ATTENDANCE_ORDERING_FIELDS:
        key = "name"
        descending = False

    if key == "status":
        queryset = queryset.annotate(
            _attendance_status_order=Case(
                *(
                    When(status=status_code, then=Value(rank))
                    for rank, status_code in enumerate(ATTENDANCE_STATUS_ORDER)
                ),
                default=Value(len(ATTENDANCE_STATUS_ORDER)),
                output_field=IntegerField(),
            )
        )
    elif key == "not_arrived":
        queryset = queryset.annotate(
            _attendance_not_arrived_order=Case(
                When(status__in=("UNSET", "ABSENT"), then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )

    prefix = "-" if descending else ""
    ordering = [f"{prefix}{ATTENDANCE_ORDERING_FIELDS[key]}"]
    if key not in {"id", "name"}:
        ordering.append("enrollment__student__name")
    if key != "id":
        ordering.append("id")
    return queryset.order_by(*student_name_codepoint_ordering(
        ordering, name_field="enrollment__student__name",
    ))


def _secession_status_conflict(instance, requested_status):
    if (
        instance.status == "SECESSION"
        and requested_status is not None
        and requested_status != "SECESSION"
    ):
        return Response(
            {"detail": "퇴원 처리된 출결 상태는 일반 수정으로 되돌릴 수 없습니다."},
            status=status.HTTP_409_CONFLICT,
        )
    return None


class AttendanceListPagination(PageNumberPagination):
    """출결 목록 — 학생 도메인과 동일하게 page_size 쿼리 허용, 총계 표기용 count 반환."""
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 500


class AttendanceMutationConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "출결 대상 정보가 변경되었습니다. 새로고침 후 다시 시도해 주세요."


def _work_mark_request(request):
    params = request.query_params
    keys = {name for name in params if name.startswith("work_")}
    if not keys:
        return False
    required = {"work_unset", "work_session", "work_enrollment"}
    if (
        request.method != "PATCH" or not required <= keys <= required | {"work_schedule"}
        or any(len(params.getlist(key)) != 1 for key in keys)
        or params.get("work_unset") != "1"
        or not isinstance(request.data, dict) or set(request.data) != {"status"}
        or request.data["status"] in ("UNSET", "SECESSION")
    ):
        raise ValidationError({"detail": "미입력 출결은 선택한 한 학생의 출결 상태만 입력할 수 있습니다."})
    return True


def _require_unset_mark(request, instance):
    params = request.query_params
    if (
        instance.status != "UNSET" or str(instance.session_id) != params["work_session"]
        or str(instance.enrollment_id) != params["work_enrollment"]
        or not instance.session.lecture.is_active
    ):
        raise AttendanceMutationConflict()
    try:
        ids = schedule_enrollment_ids(
            tenant=request.tenant, session_id=instance.session_id, value=params.get("work_schedule"),
        )
    except NotFound:
        raise AttendanceMutationConflict() from None
    eligible = session_work_students(tenant=request.tenant, session=instance.session, schedule_ids=ids)
    if not eligible.filter(pk=instance.enrollment_id, mark__pk=instance.pk, mark__status="UNSET").exists():
        raise AttendanceMutationConflict()


@extend_schema_view(partial_update=extend_schema(parameters=[
    OpenApiParameter("work_unset", int, description="1 requires the selected work roster row still to be unset."),
    OpenApiParameter("work_session", int, description="Selected session. Required with work_unset."),
    OpenApiParameter("work_enrollment", int, description="Selected enrollment. Required with work_unset."),
    OpenApiParameter("work_schedule", int, description="Omit for all, 0 for unassigned, or the selected schedule."),
]))
class AttendanceViewSet(ModelViewSet):
    """
    lectures/attendance
    """

    serializer_class = AttendanceSerializer
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    pagination_class = AttendanceListPagination

    filter_backends = [DjangoFilterBackend, SearchFilter]
    filterset_class = AttendanceFilter
    search_fields = [
        "enrollment__student__name",
        "enrollment__student__phone",
        "enrollment__student__parent_phone",
    ]

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        qs = (
            Attendance.objects
            .filter(tenant=tenant)
            .filter(enrollment__student__deleted_at__isnull=True)
            .select_related(
                "session",
                "session__lecture",
                "enrollment",
                "enrollment__student",
            )
        )
        action = getattr(self, "action", None)
        if action == "list":
            schedule_ids = schedule_enrollment_ids(
                tenant=tenant, session_id=self.request.query_params.get("session"),
                value=self.request.query_params.get("schedule"),
            )
            if schedule_ids is not None:
                qs = qs.filter(enrollment_id__in=schedule_ids)
            qs = _apply_attendance_ordering(
                qs,
                self.request.query_params.get("ordering"),
            )
        return qs

    def _lock_attendance_rows(self, queryset, *, snapshot_rows=None, work_session_id=None):
        """Keep these five attendance mutations in the roster's parent lock order."""
        tenant = self.request.tenant
        queryset = queryset.filter(tenant=tenant).select_related(
            "enrollment__student", "session__lecture",
        )
        if snapshot_rows is None:
            snapshot_rows = list(queryset.order_by("id"))

        def identity(row):
            return (
                row.enrollment_id, row.enrollment.student_id, row.enrollment.lecture_id,
                row.session_id, row.session.lecture_id,
                row.tenant_id, row.enrollment.tenant_id, row.enrollment.student.tenant_id,
                row.session.lecture.tenant_id,
            )

        snapshot = {row.id: identity(row) for row in snapshot_rows}
        if any(any(scope != tenant.id for scope in relation[5:]) for relation in snapshot.values()):
            raise NotFound("출결 기록을 찾을 수 없습니다.")
        student_ids = sorted({row.enrollment.student_id for row in snapshot_rows})
        enrollment_ids = sorted({row.enrollment_id for row in snapshot_rows})
        locked_students, locked_enrollments = enroll_repo.lock_attendance_parent_rows(
            tenant=tenant, student_ids=student_ids, enrollment_ids=enrollment_ids,
        )
        if locked_students != tuple(student_ids) or locked_enrollments != tuple(enrollment_ids):
            if self.action in {"destroy", "partial_update", "update"} and not queryset.filter(id__in=snapshot).exists():
                raise NotFound("출결 기록을 찾을 수 없습니다.")
            raise AttendanceMutationConflict()
        if work_session_id is not None:
            # Same order as schedule copy: student, enrollment, lesson, then the mark.
            if not Session.objects.select_for_update(of=("self",)).filter(
                pk=work_session_id, lecture__tenant=tenant,
            ).exists():
                raise AttendanceMutationConflict()
        rows = list(
            queryset.filter(id__in=snapshot).select_for_update(of=("self",)).order_by("id")
        )
        if snapshot and not rows and self.action in {"destroy", "partial_update", "update"}:
            raise NotFound("출결 기록을 찾을 수 없습니다.")
        if {row.id: identity(row) for row in rows} != snapshot:
            raise AttendanceMutationConflict()
        return rows

    def get_object(self):
        instance = super().get_object()
        if self.action in {"destroy", "partial_update", "update"}:
            from_work = self.action != "destroy" and _work_mark_request(self.request)
            # DRF already read the filtered row. Compare that identity with the locked read.
            rows = self._lock_attendance_rows(
                self.filter_queryset(self.get_queryset()).filter(pk=instance.pk),
                snapshot_rows=[instance],
                work_session_id=instance.session_id if from_work else None,
            )
            if not rows:
                raise NotFound("출결 기록을 찾을 수 없습니다.")
            instance = rows[0]
            self.check_object_permissions(self.request, instance)
            if from_work:
                _require_unset_mark(self.request, instance)
        return instance

    def perform_create(self, serializer):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Tenant is required.")
        serializer.save(tenant=tenant)

    def create(self, request, *args, **kwargs):
        return Response(
            {"detail": "출결 등록은 bulk_create 엔드포인트를 사용해야 합니다."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @action(detail=False, methods=["get"], url_path="arrival-overview")
    def arrival_overview(self, request):
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Tenant is required.")
        return Response(build_arrival_overview(tenant=tenant))

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        partial = kwargs.get("partial", False)
        new_status = request.data.get("status")
        restore = "restore_scope" in request.data
        withdraw = new_status == "SECESSION" and (
            partial or instance.status != "SECESSION"
            or "secession_scope" in request.data or "confirm_secession" in request.data
        )
        if not restore:
            conflict = _secession_status_conflict(instance, new_status)
            if conflict is not None:
                return conflict

        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        if restore or withdraw:
            if restore:
                changed = self._restore_attendance(request, instance, new_status, partial=partial)
            else:
                changed = self._withdraw_attendance(request, instance)
            if partial and not {"memo", "planned_arrival_date", "planned_arrival_time"}.intersection(
                serializer.validated_data
            ):
                return Response(self.get_serializer(changed).data)
            # PUT and confirmed withdrawal PATCH can include validated edits on this row.
            serializer.instance = changed
        self.perform_update(serializer)
        instance = serializer.instance
        if restore or withdraw:
            instance.refresh_from_db()
        elif "status" in request.data:
            reconcile_learning_todo_targets(instance)
        return Response(self.get_serializer(instance).data)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        tenant = getattr(request, "tenant", None)
        enrollment = instance.enrollment
        session = instance.session
        exam_ids = list(get_exams_for_session(session).values_list("id", flat=True))

        instance.delete()
        counts = self._remove_session_targets(tenant=tenant, enrollment=enrollment, session=session, exam_ids=exam_ids)

        logger.info(
            "ATTENDANCE_DELETE enrollment_id=%s session_id=%s tenant_id=%s — "
            "attendance removed, session_enrollments=%s, exam_enrollments=%s, homework_assignments=%s",
            enrollment.id, session.id, tenant.id if tenant else None, *counts,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _remove_session_targets(*, tenant, enrollment, session, exam_ids):
        session_enrollment_deleted, _ = SessionEnrollment.objects.filter(
            tenant=tenant,
            session=session,
            enrollment=enrollment,
        ).delete()

        exam_enrollment_deleted = 0
        if exam_ids:
            remaining_exam_ids = set(
                SessionEnrollment.objects.filter(
                    tenant=tenant,
                    enrollment=enrollment,
                    session__lecture_id=enrollment.lecture_id,
                    session__exams__id__in=exam_ids,
                )
                .exclude(session_id__in=Attendance.objects.filter(
                    tenant=tenant, enrollment=enrollment, status="SECESSION",
                ).values("session_id"))
                .values_list("session__exams__id", flat=True)
                .distinct()
            )
            removable_exam_ids = [exam_id for exam_id in exam_ids if exam_id not in remaining_exam_ids]
            exam_enrollment_deleted, _ = ExamEnrollment.objects.filter(
                exam_id__in=removable_exam_ids,
                enrollment=enrollment,
                enrollment__tenant=tenant,
            ).delete()

        homework_assignment_deleted, _ = HomeworkAssignment.objects.filter(
            tenant=tenant,
            session=session,
            enrollment=enrollment,
        ).delete()

        return session_enrollment_deleted, exam_enrollment_deleted, homework_assignment_deleted

    # =========================================================
    # 0️⃣ 퇴원 처리 (SECESSION → 수강등록 비활성화 + 시험/과제 대상 제외)
    # =========================================================
    def _restore_attendance(self, request, instance, new_status, *, partial):
        scope = request.data["restore_scope"]
        if (scope not in ("session", "lecture") or new_status not in ATTENDANCE_STATUS_ORDER
                or new_status == "SECESSION" or "secession_scope" in request.data
                or "confirm_secession" in request.data
                or (partial and set(request.data) != {"status", "restore_scope"})):
            raise ValidationError({"detail": "복구 범위와 변경할 출결 상태를 확인해 주세요."})
        enrollment = instance.enrollment
        # A retry after a lost response may read back the same committed result.
        if instance.status != "SECESSION":
            if (instance.status == new_status and enrollment.status == "ACTIVE"
                    and SessionEnrollment.objects.filter(
                        tenant=request.tenant, enrollment_id=enrollment.id, session_id=instance.session_id,
                    ).exists()):
                return instance
            raise AttendanceMutationConflict()
        expected = {"session": "ACTIVE", "lecture": "INACTIVE"}[scope]
        if enrollment.status != expected:
            raise AttendanceMutationConflict()
        if scope == "lecture":
            enroll_repo.mark_unrecorded_memberships_withdrawn(tenant=request.tenant, enrollment=enrollment)
            enrollment.status = "ACTIVE"
            enrollment.save(update_fields=["status"])
        restored = ensure_session_roster_membership(
            tenant=request.tenant, session=instance.session, enrollment=enrollment,
            allow_session_reregistration=True,
        ).attendance
        restored.status = new_status
        restored.save(update_fields=["status"])
        reconcile_learning_todo_targets(restored)
        return restored

    def _withdraw_attendance(self, request, instance):
        # Omitted scope preserves the existing client contract during rollout.
        scope = request.data.get("secession_scope", "lecture")
        if not parse_bool(request.data.get("confirm_secession", False), field_name="confirm_secession"):
            raise ValidationError({"detail": "퇴원 처리는 confirm_secession: true를 포함해야 합니다."})
        tenant = getattr(request, "tenant", None)
        enrollment = instance.enrollment

        if scope == "session":
            self._remove_session_targets(
                tenant=tenant, enrollment=enrollment, session=instance.session,
                exam_ids=list(get_exams_for_session(instance.session).values_list("id", flat=True)),
            )
            instance.status = "SECESSION"
            instance.save(update_fields=["status"])
            logger.info(
                "SESSION_SECESSION enrollment_id=%s session_id=%s tenant_id=%s",
                enrollment.id, instance.session_id, tenant.id,
            )
            return instance

        enroll_repo.mark_unrecorded_memberships_withdrawn(tenant=tenant, enrollment=enrollment)
        if instance.status == "SECESSION" and enrollment.status == "INACTIVE":
            return instance

        # 수강등록 비활성화
        Enrollment.objects.filter(
            id=enrollment.id, tenant=tenant
        ).update(status="INACTIVE")
        deactivate_fees_for_enrollment(enrollment)

        # 해당 수강등록의 모든 출결을 SECESSION으로 변경
        Attendance.objects.filter(
            tenant=tenant, enrollment=enrollment
        ).update(status="SECESSION")

        # 시험 응시 대상에서 제거 (enrollment__tenant 방어 필터)
        ExamEnrollment.objects.filter(
            enrollment=enrollment, enrollment__tenant=tenant,
        ).delete()

        # 과제 대상에서 제거
        HomeworkAssignment.objects.filter(
            tenant=tenant, enrollment=enrollment
        ).delete()

        logger.info(
            "SECESSION enrollment_id=%s student_id=%s tenant_id=%s — "
            "enrollment INACTIVE, exam/homework enrollments removed",
            enrollment.id,
            enrollment.student_id,
            tenant.id,
        )

        instance.refresh_from_db()
        return instance

    # =========================================================
    # 0-1️⃣ 전체 현장 출석 (세션 내 모든 출결을 PRESENT로 일괄 변경)
    # =========================================================
    @transaction.atomic
    @action(detail=False, methods=["post"], url_path="bulk_set_present")
    def bulk_set_present(self, request):
        tenant = getattr(request, "tenant", None)
        session_id = request.data.get("session")
        if not session_id:
            return Response(
                {"detail": "session은 필수입니다"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        session_id = roster_object_id(session_id, "session")
        session = enroll_repo.get_session_with_lecture_by_id_for_tenant(session_id, tenant)
        if not session:
            raise NotFound("세션을 찾을 수 없습니다.")
        if session.lecture.tenant_id != tenant.id:
            raise NotFound("세션을 찾을 수 없습니다.")

        # 변경 대상과 직전 상태를 잠근 채 수집한다. 응답의 서명 토큰으로만
        # 같은 테넌트/차시에서 원자적으로 되돌릴 수 있다.
        target_qs = Attendance.objects.filter(
            tenant=tenant, session=session,
        ).exclude(
            status="PRESENT",
        ).exclude(
            status="SECESSION",
        ).exclude(
            enrollment__status="INACTIVE",
        )
        schedule_ids = schedule_enrollment_ids(tenant=tenant, session_id=session.id, value=request.data.get("schedule"))
        if schedule_ids is not None:
            target_qs = target_qs.filter(enrollment_id__in=schedule_ids)
        locked = self._lock_attendance_rows(target_qs)
        target_rows = [(row.id, row.status) for row in locked]
        target_ids = [attendance_id for attendance_id, _ in target_rows]

        batch = uuid4()
        updated = Attendance.objects.filter(tenant=tenant, session=session, id__in=target_ids).update(
            status="PRESENT", bulk_present_batch=batch,
        )
        for attendance in locked:
            attendance.status = "PRESENT"
            attendance.bulk_present_batch = batch
        reconcile_roster_learning_todo_targets(locked)

        undo_token = None
        if target_rows:
            undo_token = signing.dumps(
                {
                    "version": 2,
                    "batch": str(batch),
                    "tenant_id": tenant.id,
                    "session_id": session.id,
                    "changes": target_rows,
                },
                salt=BULK_PRESENT_UNDO_SALT,
                compress=True,
            )

        # 일반 강의 전체 출석은 행정 작업 — 알림톡 발송하지 않음.
        # 입실/결석 안내는 출결 저장과 분리된 수동 preview → confirm 경로만 사용한다.

        return Response(
            {
                "updated": updated,
                "session": session.id,
                "undo_token": undo_token,
                "undo_expires_in": BULK_PRESENT_UNDO_MAX_AGE_SECONDS if undo_token else None,
            },
            status=status.HTTP_200_OK,
        )

    # =========================================================
    # 0-2️⃣ 전체 현장 출석 되돌리기 (서명된 직전 상태를 원자적으로 복원)
    # =========================================================
    @transaction.atomic
    @action(detail=False, methods=["post"], url_path="bulk_undo_present")
    def bulk_undo_present(self, request):
        tenant = getattr(request, "tenant", None)
        undo_token = request.data.get("undo_token")
        if not isinstance(undo_token, str) or not undo_token:
            return Response(
                {"detail": "undo_token은 필수입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = signing.loads(
                undo_token,
                salt=BULK_PRESENT_UNDO_SALT,
                max_age=BULK_PRESENT_UNDO_MAX_AGE_SECONDS,
            )
        except signing.SignatureExpired:
            return Response(
                {"detail": "되돌리기 가능 시간이 지났습니다. 현재 출결을 확인해 주세요."},
                status=status.HTTP_409_CONFLICT,
            )
        except signing.BadSignature:
            return Response(
                {"detail": "유효하지 않은 되돌리기 요청입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(payload, dict) or payload.get("version") not in (1, 2):
            return Response(
                {"detail": "지원하지 않는 되돌리기 요청입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if payload.get("tenant_id") != tenant.id:
            raise NotFound("되돌릴 출결 기록을 찾을 수 없습니다.")

        if payload["version"] == 1:
            return Response(
                {"detail": "이전 일괄 출석 이후의 변경을 확인할 수 없습니다. 현재 출결을 확인해 주세요."},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            batch = UUID(str(payload.get("batch")))
        except ValueError:
            return Response(
                {"detail": "유효하지 않은 되돌리기 요청입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        session_id = payload.get("session_id")
        changes = payload.get("changes")
        if not isinstance(session_id, int) or not isinstance(changes, list) or not changes:
            return Response(
                {"detail": "되돌릴 출결 기록이 없습니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        previous_status_by_id = {}
        valid_statuses = {choice for choice, _ in Attendance._meta.get_field("status").choices}
        for change in changes:
            if (
                not isinstance(change, (list, tuple))
                or len(change) != 2
                or not isinstance(change[0], int)
                or not isinstance(change[1], str)
                or change[1] not in valid_statuses
                or change[1] in {"PRESENT", "SECESSION"}
            ):
                return Response(
                    {"detail": "유효하지 않은 출결 복원 정보입니다."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            previous_status_by_id[change[0]] = change[1]

        if len(previous_status_by_id) != len(changes):
            return Response(
                {"detail": "중복된 출결 복원 정보입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        session = (
            Session.objects.select_related("lecture")
            .filter(id=session_id, lecture__tenant=tenant)
            .first()
        )
        if not session:
            raise NotFound("세션을 찾을 수 없습니다.")

        rows = self._lock_attendance_rows(
            Attendance.objects.filter(
                tenant=tenant,
                session=session,
                id__in=previous_status_by_id,
            )
        )
        if (
            len(rows) != len(previous_status_by_id)
            or any(
                row.status != "PRESENT" or row.bulk_present_batch != batch or row.enrollment.status == "INACTIVE"
                for row in rows
            )
        ):
            return Response(
                {"detail": "일부 출결이 이미 변경되어 안전하게 되돌릴 수 없습니다. 현재 상태를 확인해 주세요."},
                status=status.HTTP_409_CONFLICT,
            )

        for row in rows:
            row.status = previous_status_by_id[row.id]
            row.bulk_present_batch = None
        Attendance.objects.bulk_update(rows, ["status", "bulk_present_batch"])
        reconcile_roster_learning_todo_targets(rows)

        return Response(
            {"restored": len(rows), "session": session.id},
            status=status.HTTP_200_OK,
        )

    # =========================================================
    # 1️⃣ 세션 기준 학생 등록
    # =========================================================
    @transaction.atomic
    @action(detail=False, methods=["post"])
    def bulk_create(self, request):
        tenant = getattr(request, "tenant", None)

        session_id = request.data.get("session")
        student_ids = request.data.get("students", [])

        created = create_attendance_roster(
            tenant=tenant,
            session_id=session_id,
            student_ids=student_ids,
        )
        # 차시 학생 등록(bulk_create)은 행정 작업 — 입실 알림톡을 발송하지 않음.
        # 일반 강의 입실/결석 안내는 별도 수동 preview → confirm 경로만 사용한다.

        return Response(
            self.get_serializer(created, many=True).data,
            status=status.HTTP_201_CREATED,
        )

    # =========================================================
    # 2️⃣ 강의 × 차시 출결 매트릭스
    # =========================================================
    @action(detail=False, methods=["get"], url_path="matrix")
    def matrix(self, request):
        tenant = getattr(request, "tenant", None)

        lecture_id = parse_query_int(request.query_params, "lecture", min_value=1)
        if lecture_id is None:
            return Response(
                {"detail": "lecture 파라미터는 필수입니다"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        lecture = enroll_repo.get_lecture_by_id_tenant_raw(lecture_id, tenant)
        if not lecture:
            raise NotFound("강의를 찾을 수 없습니다.")

        sessions = enroll_repo.get_sessions_for_lecture_ordered(lecture)

        enrollment_ids = list(enroll_repo.get_session_enrollment_enrollment_ids(tenant, lecture))
        enrollments = enroll_repo.get_enrollments_by_ids_all(enrollment_ids, tenant)

        attendances = enroll_repo.get_attendances_for_lecture(tenant, lecture, enrollments)

        attendance_map = {
            (a.enrollment_id, a.session_id): a
            for a in attendances
        }

        # ✅ 클리닉 하이라이트 일괄 계산
        highlight_map = compute_clinic_highlight_map(
            tenant=tenant,
            enrollment_ids=set(en.id for en in enrollments),
        )

        students_payload = []

        for en in enrollments:
            # profile_photo_url
            profile_photo_url = None
            r2_key = getattr(en.student, "profile_photo_r2_key", None) or ""
            if r2_key:
                try:
                    from django.conf import settings as _settings
                    from academy.adapters.storage.r2_presign import create_presigned_get_url
                    profile_photo_url = create_presigned_get_url(r2_key, expires_in=3600, bucket=_settings.R2_STORAGE_BUCKET)
                except Exception:
                    pass

            row = {
                "student_id": en.student.id,
                "name": en.student.name,
                "phone": en.student.phone,
                "parent_phone": en.student.parent_phone,
                "profile_photo_url": profile_photo_url,
                "name_highlight_clinic_target": highlight_map.get(en.id, False),
                "attendance": {},
            }

            for s in sessions:
                att = attendance_map.get((en.id, s.id))
                if att:
                    row["attendance"][str(s.id)] = {
                        "attendance_id": att.id,
                        "status": att.status,
                    }

            students_payload.append(row)

        return Response(
            {
                "lecture": {
                    "id": lecture.id,
                    "title": lecture.title,
                    "color": (lecture.color or "#3b82f6"),
                },
                "sessions": [
                    {
                        "id": s.id,
                        "order": s.order,
                        "session_type": s.session_type,
                        "regular_order": s.regular_order,
                        "display_label": s.display_label,
                        "title": s.title,
                        "date": s.date,
                    }
                    for s in sessions
                ],
                "students": AttendanceMatrixStudentSerializer(
                    students_payload, many=True
                ).data,
            }
        )

    # =========================================================
    # 3️⃣ 엑셀 내보내기 (워커 비동기)
    # POST /api/v1/lectures/attendance/excel/ body: { "lecture_id": int }
    # 응답: { "job_id", "status": "PENDING" } → 클라이언트는 GET /api/v1/jobs/<job_id>/ 폴링 후 result.download_url 로 다운로드
    # =========================================================
    @action(detail=False, methods=["post"], url_path="excel")
    def excel(self, request):
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response(
                {"detail": "tenant가 필요합니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        lecture_id = request.data.get("lecture_id") or request.query_params.get("lecture")
        if not lecture_id:
            return Response(
                {"detail": "lecture_id(또는 lecture)는 필수입니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        lecture = enroll_repo.get_lecture_by_id_tenant_raw(lecture_id, tenant)
        if not lecture:
            raise NotFound("강의를 찾을 수 없습니다.")

        out = dispatch_job(
            job_type="attendance_excel_export",
            payload={
                "tenant_id": str(tenant.id),
                "lecture_id": int(lecture.id),
            },
            tenant_id=str(tenant.id),
            source_domain="attendance",
            source_id=str(lecture.id),
            tier="basic",
        )
        if not out.get("ok"):
            return Response(
                {"detail": out.get("error", "job 등록 실패")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        logger.info(
            "ATTENDANCE_EXCEL_EXPORT dispatch job_id=%s tenant_id=%s lecture_id=%s",
            out["job_id"],
            tenant.id,
            lecture.id,
        )
        return Response(
            {"job_id": out["job_id"], "status": "PENDING"},
            status=status.HTTP_202_ACCEPTED,
        )
