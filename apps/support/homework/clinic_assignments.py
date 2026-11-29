"""Outstanding assigned homework without a persisted clinic decision."""

from django.db.models import Case, Exists, F, OuterRef, Q, Subquery, When
from django.utils import timezone

from apps.domains.attendance.models import Attendance
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import Homework, HomeworkScore
from apps.domains.lectures.models import SessionSchedule, SessionScheduleMembership
from apps.domains.progress.models import AssessmentCorrection, ClinicLink
from apps.support.attendance.learning_todo_eligibility import INELIGIBLE_LEARNING_TODO_STATUSES
from apps.support.homework.submission_state import homework_submission_state
from apps.support.student_app.learning_todo_policy import ongoing_lecture_filter
from apps.support.submissions.dependencies import homework_submission_revisions
from apps.support.submissions.homework_acceptance_queries import homework_accepted_keys


def outstanding_homework_assignments(
    *, tenant, enrollment_ids=None, session_id=None, section_id=None, assignment_id=None
):
    """Find due, ungraded work from the assignment itself. Reading never records a grade."""
    now = timezone.localtime()
    today = now.date()
    pair = {"enrollment_id": OuterRef("enrollment_id"), "session_id": OuterRef("session_id")}
    score = HomeworkScore.objects.filter(**pair, homework_id=OuterRef("homework_id"))
    source = dict(tenant=tenant, **pair, source_type="homework", source_id=OuterRef("homework_id"))
    history = ClinicLink.objects.filter(**source)
    current = history.filter(
        Q(is_auto=True) | Q(meta__kind=ClinicLink.HOMEWORK_PLAN_KIND),
        resolved_at__isnull=True,
    ).order_by("-cycle_no", "-pk")
    attendance = Attendance.objects.filter(tenant=tenant, **pair)
    first = score.filter(attempt_index=1)
    rows = (
        HomeworkAssignment.objects.filter(
            ongoing_lecture_filter(today=today, prefix="session__lecture"),
            Q(session__lecture__start_date__isnull=True) | Q(session__lecture__start_date__lte=today),
            tenant=tenant,
            enrollment__tenant=tenant,
            enrollment__status="ACTIVE",
            enrollment__student__tenant=tenant,
            enrollment__student__deleted_at__isnull=True,
            session__lecture__tenant=tenant,
            session__lecture_id=F("enrollment__lecture_id"),
            homework__tenant=tenant,
            homework__session_id=F("session_id"),
            homework__homework_type=Homework.HomeworkType.REGULAR,
        )
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .exclude(
            session__homework_policy__clinic_enabled=False,
        )
        .exclude(session__homework_policy__clinic_on_fail=False)
        .filter(
            ~Exists(score.filter(Q(score__isnull=False) | Q(passed=True) | Q(teacher_approved=True))),
            ~Exists(AssessmentCorrection.objects.filter(**source, completed=True)),
            ~Exists(history) | Exists(current),
            ~Exists(attendance.filter(status__in=INELIGIBLE_LEARNING_TODO_STATUSES)),
            Exists(attendance.filter(status="ONLINE"))
            | Exists(first.filter(meta__status=HomeworkScore.MetaStatus.NOT_SUBMITTED))
            | Exists(current),
        )
    )
    if enrollment_ids is not None:
        rows = rows.filter(enrollment_id__in=enrollment_ids)
    if session_id is not None:
        rows = rows.filter(session_id=session_id)
    if assignment_id is not None:
        rows = rows.filter(pk=assignment_id)
    if section_id is not None:
        from academy.adapters.db.django.repositories_clinic_targets import filter_links_by_section

        rows = filter_links_by_section(rows, tenant=tenant, section_id=section_id)

    # Split-date classes use the exact enrollment's schedule, including after a move.
    configured = Exists(SessionSchedule.objects.filter(session_id=OuterRef("session_id")))
    membership = SessionScheduleMembership.objects.filter(
        session_enrollment__tenant=tenant,
        session_enrollment__enrollment_id=OuterRef("enrollment_id"),
        session_enrollment__session_id=OuterRef("session_id"),
        schedule__session_id=OuterRef("session_id"),
    )
    rows = list(
        rows.alias(
            class_date=Case(
                When(configured, then=Subquery(membership.values("schedule__date")[:1])), default=F("session__date")
            ),
            class_end=Case(
                When(configured, then=Subquery(membership.values("schedule__end_time")[:1])),
                default=F("session__section__end_time"),
            ),
        )
        .filter(
            Q(class_date__lt=today) | Q(class_date=today, class_end__lte=now.time()),
        )
        .annotate(
            open_clinic_link_id=Subquery(current.values("pk")[:1]),
            initial_meta=Subquery(first.values("meta")[:1]),
            reviewed_revision=Subquery(first.values("reviewed_submission_revision")[:1]),
        )
        .select_related("enrollment__student", "homework", "session__section", "session__lecture__tenant")
    )
    if not rows:
        return []
    scope = dict(
        tenant=tenant,
        enrollment_ids={row.enrollment_id for row in rows},
        homework_ids={row.homework_id for row in rows},
    )
    accepted = homework_accepted_keys(**scope)
    revisions = homework_submission_revisions(**scope)
    projected = []
    for row in rows:
        if (row.homework_id, row.session_id, row.enrollment_id) in accepted:
            continue
        meta = row.initial_meta if isinstance(row.initial_meta, dict) else {}
        row.submission_state = homework_submission_state(
            reviewed=False,
            submitted_revision=revisions.get((row.enrollment_id, row.homework_id)),
            reviewed_revision=row.reviewed_revision
            if meta.get("status") == HomeworkScore.MetaStatus.NOT_SUBMITTED
            else None,
        )
        projected.append(row)
    return projected
