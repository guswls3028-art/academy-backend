"""Tenant-scoped schedule projections for attendance, results and student screens."""
from django.db.models import Case, Count, DateField, Exists, F, IntegerField, OuterRef, Subquery, Value, When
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


def staff_schedule_progress_annotations(*, tenant, day=None):
    """Count entered statuses and eligible enrollments over the same session scope."""
    active = get_enrollment_model().objects.filter(
        tenant=tenant, lecture_id=OuterRef("lecture_id"), status="ACTIVE",
        student__tenant=tenant, student__deleted_at__isnull=True,
    ).order_by()
    section = active.filter(
        section_assignment__tenant=tenant, section_assignment__class_section_id=OuterRef("section_id"),
        section_assignment__class_section__tenant=tenant,
        section_assignment__class_section__lecture_id=OuterRef("lecture_id"),
    )
    if day is not None:
        configured = Exists(SessionSchedule.objects.filter(session_id=OuterRef("pk"), session__lecture__tenant=tenant))
        assigned = active.filter(
            session_enrollments__tenant=tenant, session_enrollments__session_id=OuterRef("pk"),
            session_enrollments__schedule_membership__schedule__session_id=OuterRef("pk"),
            session_enrollments__schedule_membership__schedule__date=day,
        )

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

    return {
        "attendance_total": scoped_count(~Exists(mark.filter(status="SECESSION"))),
        "attendance_filled": scoped_count(Exists(mark.exclude(status__in=("UNSET", "SECESSION")))),
    }


__all__ = ["schedule_enrollment_ids", "student_schedule_annotations", "staff_schedule_progress_annotations"]
