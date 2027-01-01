"""Tenant-scoped schedule projections for attendance, results and student screens."""
from django.db.models import (
    Case, Count, DateField, Exists, F, FilteredRelation, IntegerField, OuterRef, Q, Subquery, Value, When,
)
from django.db.models.functions import Coalesce
from apps.domains.lectures.models import SessionSchedule, SessionScheduleMembership
from apps.domains.lectures.services.schedules import schedule_enrollment_ids
from apps.support.lectures.filter_dependencies import get_enrollment_model
from apps.support.lectures.schedule_dependencies import Attendance


def student_schedule_annotations(*, tenant, student, session_ref="pk", date_ref="date", enrollment_ref=None, end_time_ref=None):
    schedule = SessionScheduleMembership.objects.filter(
        schedule__session_id=OuterRef(session_ref), schedule__session__lecture__tenant=tenant,
        session_enrollment__session_id=OuterRef(session_ref), session_enrollment__tenant=tenant,
        session_enrollment__enrollment__tenant=tenant,
        session_enrollment__enrollment__student=student,
    ).order_by("pk")
    if enrollment_ref is not None:
        schedule = schedule.filter(session_enrollment__enrollment_id=OuterRef(enrollment_ref))
    configured = SessionSchedule.objects.filter(session_id=OuterRef(session_ref), session__lecture__tenant=tenant)
    annotations = {
        "schedule_configured": Exists(configured),
        "effective_date": Case(
            When(Exists(configured), then=Subquery(schedule.values("schedule__date")[:1])),
            default=F(date_ref), output_field=DateField(),
        ),
        "schedule_label": Subquery(schedule.values("schedule__label")[:1]),
        "schedule_start_time": Subquery(schedule.values("schedule__start_time")[:1]),
    }
    if end_time_ref is not None:
        annotations["effective_end_time"] = Case(
            When(Exists(configured), then=Subquery(schedule.values("schedule__end_time")[:1])), default=F(end_time_ref),
        )
    return annotations


def _staff_rosters(*, tenant, lecture_id, section_id, session_id, day):
    """Use the same enrollment identities in a correlated count and its staff drilldown."""
    active = get_enrollment_model().objects.filter(
        tenant=tenant, lecture_id=lecture_id, status="ACTIVE",
        student__tenant=tenant, student__deleted_at__isnull=True,
    ).order_by()
    section = active.filter(
        section_assignment__tenant=tenant, section_assignment__class_section_id=section_id,
        section_assignment__class_section__tenant=tenant,
        section_assignment__class_section__lecture_id=lecture_id,
    )
    assigned = active.filter(
        session_enrollments__tenant=tenant, session_enrollments__session_id=session_id,
        session_enrollments__schedule_membership__schedule__session_id=session_id,
        session_enrollments__schedule_membership__schedule__date=day,
    )
    return active, section, assigned


def session_work_students(*, tenant, session, schedule_ids):
    """Bound one lesson's real marks and grading candidates to the staff roster."""
    active, section, _ = _staff_rosters(
        tenant=tenant, lecture_id=session.lecture_id, section_id=session.section_id,
        session_id=session.pk, day=None,
    )
    roster = section if session.section_id else active
    if schedule_ids is not None:
        roster = roster.filter(pk__in=schedule_ids)
    return roster.annotate(mark=FilteredRelation(
        "attendances", condition=Q(attendances__tenant=tenant, attendances__session_id=session.pk),
    )).order_by("student__name", "pk").values_list("pk", "student__name", "mark__pk", "mark__status")


def staff_schedule_progress_annotations(*, tenant, day=None):
    """Count recorded, unset and absent marks on the staff-visible roster."""
    active, section, assigned = _staff_rosters(
        tenant=tenant, lecture_id=OuterRef("lecture_id"), section_id=OuterRef("section_id"),
        session_id=OuterRef("pk"), day=day,
    )
    if day is not None:
        configured = Exists(SessionSchedule.objects.filter(session_id=OuterRef("pk"), session__lecture__tenant=tenant))

    # A student restored in another session can still have a withdrawal here.
    mark = Attendance.objects.filter(
        tenant=tenant, enrollment_id=OuterRef("pk"), session_id=OuterRef(OuterRef("pk")),
    )

    def count(roster, condition):
        rows = roster.filter(condition).values("lecture_id").annotate(total=Count("pk")).values("total")
        return Coalesce(Subquery(rows), Value(0))

    def scoped_count(condition):
        cases = []
        if day is not None:
            cases.append(When(configured, then=count(assigned, condition)))
        cases.append(When(section_id__isnull=False, then=count(section, condition)))
        return Case(*cases, default=count(active, condition), output_field=IntegerField())

    annotations = {
        "attendance_total": scoped_count(~Exists(mark.filter(status="SECESSION"))),
        "attendance_filled": scoped_count(Exists(mark.exclude(status__in=("UNSET", "SECESSION")))),
    }
    if day is not None:
        annotations["attendance_unset"] = scoped_count(Exists(mark.filter(status="UNSET")))
        annotations["attendance_roster_difference"] = scoped_count(~Exists(mark))
    return annotations


def staff_attendance_roster(*, tenant, session, day, schedule_id=None):
    """Return only actionable marks and missing rows, never filling in attendance on read."""
    from rest_framework.exceptions import NotFound

    active, section, assigned = _staff_rosters(
        tenant=tenant, lecture_id=session.lecture_id, section_id=session.section_id,
        session_id=session.pk, day=day,
    )
    schedules = list(session.schedules.all())
    today_ids = {s.pk for s in schedules if s.date == day}
    if schedule_id is not None and schedule_id not in today_ids:
        raise NotFound("선택한 날짜와 수업일을 다시 확인해 주세요.")
    if schedules:
        roster = assigned.annotate(group_id=F("session_enrollments__schedule_membership__schedule_id"))
        if schedule_id is not None:
            roster = roster.filter(group_id=schedule_id)
    else:
        roster = (section if session.section_id else active).annotate(group_id=Value(None, output_field=IntegerField()))
    marks = roster.annotate(mark=FilteredRelation(
        "attendances", condition=Q(attendances__tenant=tenant, attendances__session_id=session.pk),
    )).filter(Q(mark__status="UNSET") | Q(mark__pk__isnull=True))
    unset, difference = [], []
    for eid, name, group_id, mark_id in marks.order_by("student__name", "pk").values_list(
        "pk", "student__name", "group_id", "mark__pk",
    ):
        item = {"enrollment_id": eid, "student_name": name, "schedule_id": group_id}
        if mark_id is None:
            difference.append(item)
        else:
            unset.append({**item, "attendance_id": mark_id})
    return {"session_id": session.pk, "date": day.isoformat(), "unset": unset, "roster_difference": difference}


__all__ = ["schedule_enrollment_ids", "student_schedule_annotations", "staff_schedule_progress_annotations",
           "staff_attendance_roster", "session_work_students"]
