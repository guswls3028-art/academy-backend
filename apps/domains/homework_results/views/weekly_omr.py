from datetime import timedelta

from django.db import transaction
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff, is_effective_staff
from apps.core.services.tenant_access import get_active_membership_role
from apps.domains.homework_results.models import Homework, WeeklyOmrComment, WeeklyOmrDay, WeeklyOmrResponse
from apps.domains.homework_results.serializers.weekly_omr import (
    WeeklyOmrAnswerInput, WeeklyOmrCommentInput, WeeklyOmrDayInput, WeeklyOmrGrade, WeeklyOmrPhotoGrade,
    WeeklyOmrReport, WeeklyOmrStaffState, WeeklyOmrStudentDay,
)
from apps.domains.homework_results.services.weekly_omr import (
    assignments, due_date, latest_responses, public_day, question_types_for, require_weekly_omr, result,
)
from apps.domains.homework_results.services.weekly_omr_report import latest_comment, weekly_report
from apps.api.common.query_params import parse_query_int
from apps.support.homework.review_lock import lock_homework_review_target
from apps.support.homework_results.weekly_omr_dependencies import submitted_photo
from apps.support.submissions.dependencies import homework_submission_is_teacher_reviewed, homework_submission_media_lock_keys, request_student


def _advance_revision(saved, previous):
    # The homework lock serializes writes, but a coarse clock can still issue
    # the same ISO timestamp twice, even across two different attempt rows.
    if previous is not None and saved.updated_at <= previous:
        saved.updated_at = previous + timedelta(microseconds=1)
        type(saved).objects.filter(pk=saved.pk).update(updated_at=saved.updated_at)


def staff_homework(request, homework_id, *, lock=False):
    qs = Homework.objects.filter(
        tenant=request.tenant, session__lecture__tenant=request.tenant,
        homework_type=Homework.HomeworkType.REGULAR,
    ).exclude(meta__removed_from_session_at__isnull=False)
    if lock:
        qs = qs.select_for_update(of=("self",))
    return get_object_or_404(qs, pk=homework_id)


def staff_state(tenant, homework):
    day = WeeklyOmrDay.objects.filter(homework=homework).first()
    if day is None:
        return {"day": None, "rows": [], "distribution": []}
    day.homework = homework
    entries = {e.enrollment_id: e for e in latest_responses().filter(day=day)}
    rows = []
    distribution = [[0] * 5 for _ in day.answer_key]
    for assignment in assignments(tenant).filter(homework=homework).select_related("enrollment__student").order_by(
        "enrollment__student__name", "enrollment_id"
    ):
        entry = entries.get(assignment.enrollment_id)
        if entry and entry.choices:
            for counts, choice in zip(distribution, entry.choices):
                if choice in "12345":
                    counts[int(choice) - 1] += 1
        rows.append({
            "enrollment_id": assignment.enrollment_id, "student_name": assignment.enrollment.student.name,
            "response": result(day, entry),
        })
    return {
        "day": {**public_day(day), "answer_key": day.answer_key, "question_types": question_types_for(day, day.first_number, len(day.answer_key))},
        "rows": rows, "distribution": distribution,
    }


def conflict(message):
    return Response({"detail": message}, status=409)


class StaffWeeklyOmr(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=WeeklyOmrStaffState)
    def get(self, request, homework_id):
        require_weekly_omr(request)
        return Response(staff_state(request.tenant, staff_homework(request, homework_id)))

    @extend_schema(request=WeeklyOmrDayInput, responses=WeeklyOmrStaffState)
    @transaction.atomic
    def put(self, request, homework_id):
        require_weekly_omr(request)
        homework = staff_homework(request, homework_id, lock=True)
        data = WeeklyOmrDayInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        revision = values.pop("revision")
        day = WeeklyOmrDay.objects.filter(homework=homework).first()
        if revision != (day.updated_at.isoformat() if day else None):
            return conflict("다른 교사가 설정을 변경했습니다. 새로고침 후 다시 확인해 주세요.")
        if day and day.responses.exists() and (
            len(values["answer_key"]) != len(day.answer_key) or values["first_number"] != day.first_number
        ):
            return conflict("제출본이 있는 Day는 문항 수와 시작 번호를 유지해야 합니다.")
        if day and "question_types" not in values and day.question_types:
            values["question_types"] = question_types_for(day, values["first_number"], len(values["answer_key"]))
        saved, _ = WeeklyOmrDay.objects.update_or_create(homework=homework, defaults=values)
        _advance_revision(saved, day.updated_at if day else None)
        return Response(staff_state(request.tenant, homework))

    @extend_schema(request=WeeklyOmrPhotoGrade, responses=WeeklyOmrStaffState)
    @transaction.atomic
    def patch(self, request, homework_id):
        require_weekly_omr(request)
        homework = staff_homework(request, homework_id, lock=True)
        day = get_object_or_404(WeeklyOmrDay, homework=homework)
        payload = WeeklyOmrPhotoGrade(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        assignment = get_object_or_404(assignments(request.tenant), homework=homework, enrollment_id=data["enrollment_id"])
        entry = get_object_or_404(latest_responses().select_for_update(), day=day, enrollment_id=assignment.enrollment_id, via_photo=True)
        if data["revision"] != entry.updated_at.isoformat() or data["day_revision"] != day.updated_at.isoformat():
            return conflict("답안이나 정답이 변경되었습니다. 새로고침 후 다시 확인해 주세요.")
        if len(data.get("choices", "")) != len(day.answer_key):
            raise ValidationError({"choices": "사진에서 확인한 모든 문항의 선택지를 입력해 주세요."})
        entry.choices = data["choices"]
        entry.confirmed_by = request.user
        previous = entry.updated_at
        entry.save(update_fields=["choices", "confirmed_by", "updated_at"])
        _advance_revision(entry, previous)
        return Response(staff_state(request.tenant, homework))


class WeeklyOmrReportView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    @extend_schema(
        parameters=[OpenApiParameter("enrollment_id", int, required=True)],
        responses=WeeklyOmrReport,
    )
    def get(self, request, homework_id):
        require_weekly_omr(request)
        enrollment_id = parse_query_int(request.query_params, "enrollment_id", min_value=1, max_value=2**63 - 1)
        if enrollment_id is None:
            raise ValidationError({"enrollment_id": "수강 정보를 선택해 주세요."})
        scoped = assignments(request.tenant).filter(homework__weeklyomrday__isnull=False)
        staff = is_effective_staff(request.user, request.tenant)
        if not staff:
            student = request_student(request)
            if student is None:
                raise PermissionDenied("학생 또는 선택한 자녀의 보고서만 확인할 수 있습니다.")
            scoped = scoped.filter(enrollment__student=student)
        anchor = get_object_or_404(
            scoped.select_related("homework__weeklyomrday", "session__lecture", "enrollment__student"),
            homework_id=homework_id, enrollment_id=enrollment_id,
        )
        return Response(weekly_report(request.tenant, anchor, staff=staff))

    @extend_schema(request=WeeklyOmrCommentInput, responses=WeeklyOmrReport)
    @transaction.atomic
    def put(self, request, homework_id):
        require_weekly_omr(request)
        if not is_effective_staff(request.user, request.tenant):
            raise PermissionDenied("교직원만 코멘트를 작성할 수 있습니다.")
        form = WeeklyOmrCommentInput(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        # Serialize writers even when two different days point at the same student/session.
        anchor = get_object_or_404(
            assignments(request.tenant).filter(homework__weeklyomrday__isnull=False)
            .select_related("enrollment__student", "homework__weeklyomrday", "session__lecture")
            .select_for_update(of=("enrollment", "self")),
            homework_id=homework_id, enrollment_id=data["enrollment_id"],
        )
        current = latest_comment(request.tenant, anchor)
        if data["comment_version"] != (current.version if current else 0):
            return conflict("다른 교직원이 코멘트를 수정했습니다. 새로고침 후 다시 확인해 주세요.")
        if (current.comment if current else "") != data["comment"]:
            WeeklyOmrComment.objects.create(
                session_id=anchor.session_id, enrollment_id=anchor.enrollment_id, author=request.user,
                comment=data["comment"], version=data["comment_version"] + 1,
            )
        return Response(weekly_report(request.tenant, anchor, staff=True))


class StudentWeeklyOmrBase(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    def _student(self, request):
        require_weekly_omr(request)
        student = request_student(request)
        if student is None:
            raise PermissionDenied("학생·학부모 계정에서 확인할 수 있습니다.")
        return student


class StudentWeeklyOmrDays(StudentWeeklyOmrBase):
    @extend_schema(responses=WeeklyOmrStudentDay(many=True))
    def get(self, request):
        student = self._student(request)
        rows = list(assignments(request.tenant).filter(
            enrollment__student=student, homework__weeklyomrday__isnull=False,
        ).select_related("homework__weeklyomrday", "session__lecture").order_by(
            "session__lecture_id", "homework__weeklyomrday__week", "homework__weeklyomrday__day", "pk",
        ))
        deadlines = {row.homework_id: due_date(row.homework) for row in rows}
        locked = homework_submission_media_lock_keys(tenant=request.tenant,
            enrollment_ids=[row.enrollment_id for row in rows], homework_ids=deadlines)
        submitted = WeeklyOmrResponse.objects.filter(
            day__homework_id=OuterRef("homework_id"), enrollment_id=OuterRef("enrollment_id"), attempt=1,
        ).values("created_at")[:1]
        totals = {key: {"assigned": 0, "submitted": 0, "late": 0} for key in deadlines}
        groups = assignments(request.tenant).filter(homework_id__in=deadlines).annotate(
            submitted_date=TruncDate(Subquery(submitted)),
        ).values("homework_id", "submitted_date").annotate(count=Count("id"))
        for group in groups:
            key, stamp, count = group["homework_id"], group["submitted_date"], group["count"]
            totals[key]["assigned"] += count
            if stamp is not None:
                totals[key]["submitted"] += count
                if deadlines[key] and stamp > deadlines[key]:
                    totals[key]["late"] += count
        entries = {
            (e.day_id, e.enrollment_id): e for e in latest_responses().filter(
                day__homework_id__in=deadlines, enrollment__student=student, enrollment__tenant=request.tenant,
            )
        }
        items = []
        for assignment in rows:
            day = assignment.homework.weeklyomrday
            items.append({
                **public_day(day), "enrollment_id": assignment.enrollment_id, "session_id": assignment.session_id,
                "teacher_locked": (assignment.enrollment_id, assignment.homework_id) in locked,
                "class_assigned": totals[assignment.homework_id]["assigned"], "class_submitted": totals[assignment.homework_id]["submitted"],
                "class_late": totals[assignment.homework_id]["late"],
                "lecture": assignment.session.lecture.title, "response": result(day, entries.get((day.id, assignment.enrollment_id))),
            })
        return Response(items)


class StudentWeeklyOmrSubmit(StudentWeeklyOmrBase):
    @extend_schema(request=WeeklyOmrAnswerInput, responses={200: WeeklyOmrGrade, 201: WeeklyOmrGrade})
    @transaction.atomic
    def post(self, request, homework_id):
        student = self._student(request)
        if get_active_membership_role(request.user, request.tenant) != "student":
            raise PermissionDenied("학생 본인만 제출할 수 있습니다.")
        payload = WeeklyOmrAnswerInput(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        enrollment_id = data["enrollment_id"]
        assignment = get_object_or_404(assignments(request.tenant).filter(enrollment__student=student),
                                       homework_id=homework_id, enrollment_id=enrollment_id)
        homework = staff_homework(request, homework_id, lock=True)
        day = get_object_or_404(WeeklyOmrDay, homework=homework)
        if lock_homework_review_target(tenant=request.tenant, session_id=assignment.session_id,
                                       homework_id=homework_id, enrollment_id=enrollment_id) is None:
            raise PermissionDenied("현재 배정된 과제가 아닙니다.")
        entry = latest_responses().filter(day=day, enrollment_id=enrollment_id).first()
        if entry:
            same = (entry.via_photo and entry.photo_id == data.get("photo_id")) or (
                not entry.via_photo and entry.choices == data.get("choices")
            )
            if same:
                return Response(result(day, entry))
            if data.get("previous_revision") != entry.updated_at.isoformat():
                return conflict("이미 제출된 답안입니다. 최신 제출본을 확인한 뒤 다시 제출해 주세요.")
        if data["revision"] != day.updated_at.isoformat() or not day.online:
            return conflict("Day의 제출 설정이 변경되었습니다. 다시 확인해 주세요.")
        if homework_submission_is_teacher_reviewed(tenant=request.tenant, enrollment_id=enrollment_id, homework_id=homework_id):
            return conflict("선생님이 이미 확인한 과제입니다.")
        choices = data.get("choices", "")
        photo = None
        if "photo_id" in data:
            photo = submitted_photo(request.tenant, homework_id, enrollment_id, student.user_id, data["photo_id"])
            if photo is None:
                raise ValidationError({"photo_id": "이 과제에 제출한 사진을 선택해 주세요."})
        elif len(choices) != len(day.answer_key):
            raise ValidationError({"choices": "모든 문항의 선택지를 입력해 주세요."})
        saved = day.responses.create(enrollment_id=enrollment_id, choices=choices, photo=photo, via_photo=photo is not None,
                                     attempt=entry.attempt + 1 if entry else 1)
        _advance_revision(saved, entry.updated_at if entry else None)
        saved.first_submitted_at = entry.first_submitted_at if entry else saved.created_at
        return Response(result(day, saved), status=201)
