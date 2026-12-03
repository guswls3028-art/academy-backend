"""Django-only authorization for immutable report snapshots in API and messaging workers."""

from collections import defaultdict

from django.db.models import F

from apps.domains.exams.models import Exam
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.lectures.models import Session, SessionScheduleMembership
from apps.domains.results.models import ParentAssessmentComment
from apps.domains.students.models import Student
from apps.shared.utils.student_contact import contact_phone
from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session
from apps.support.results.progress_read_dependencies import (
    session_score_enrollment_ids_by_session,
    live_regular_exam_filter,
)


def reachable_report_parents(tenant, contacts):
    parents = Student.objects.filter(
        tenant=tenant,
        pk__in=contacts,
        deleted_at__isnull=True,
        parent__tenant=tenant,
        parent__user__is_active=True,
        parent__user__tenant_memberships__tenant=tenant,
        parent__user__tenant_memberships__role="parent",
        parent__user__tenant_memberships__is_active=True,
    ).values_list("pk", "parent__phone", "parent__user_id")
    return {sid: uid for sid, phone, uid in parents if contacts[sid] and contact_phone(phone) == contacts[sid]}


def publication_allowed(tenant, enrollment, publication):
    requirements = publication.assessment_scope
    if not requirements:
        return True
    identifiers = [s.split(":") for s in requirements]
    aid_by_sid = defaultdict(set)
    for kind, sid, aid, *extra in identifiers:
        if kind == "exam":
            aid_by_sid[int(sid)].add(int(aid))
    session_ids = {int(parts[1]) for parts in identifiers if parts[0] != "comment"}
    sessions = list(Session.objects.filter(pk__in=session_ids, lecture=enrollment.lecture_id, lecture__tenant=tenant))
    rosters = session_score_enrollment_ids_by_session(tenant=tenant, sessions=sessions)
    if any(enrollment.pk not in rosters.get(sid, ()) for sid in session_ids):
        return False
    targets = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session=aid_by_sid, enrollment_ids_by_session={sid: [enrollment.pk] for sid in session_ids}
    )
    allowed = set()
    schedules = dict(
        SessionScheduleMembership.objects.filter(
            session_enrollment__tenant=tenant,
            session_enrollment__enrollment=enrollment,
            schedule__session_id=F("session_enrollment__session_id"),
            schedule__session_id__in=session_ids,
        ).values_list("schedule__session_id", "schedule_id")
    )
    for sid, aid, rank, count in Exam.objects.filter(
        tenant=tenant,
        sessions__id__in=aid_by_sid.keys(),
        student_results_published=True,
        pk__in=set().union(*aid_by_sid.values()),
        **live_regular_exam_filter(),
    ).values_list("sessions__id", "pk", "student_rank_published", "student_cohort_size_published"):
        if (enrollment.pk, aid) in targets[sid]:
            key = f"exam:{sid}:{aid}"
            allowed.add(key)
            if rank:
                allowed.add(f"{key}:rank:{schedules.get(sid, 0)}")
            if count:
                allowed.add(f"{key}:size:{schedules.get(sid, 0)}")
    for sid, aid in (
        HomeworkAssignment.objects.filter(
            tenant=tenant,
            enrollment=enrollment,
            session_id__in=session_ids,
            homework__session_id=F("session_id"),
            homework__tenant=tenant,
            homework__homework_type="regular",
        )
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .values_list("session_id", "homework_id")
    ):
        allowed.add(f"homework:{sid}:{aid}")
    for pk, version in (
        ParentAssessmentComment.objects.filter(
            tenant=tenant,
            enrollment=enrollment,
            session_id__in=session_ids,
            pk__in=[int(parts[1]) for parts in identifiers if parts[0] == "comment"],
        )
        .exclude(text="")
        .values_list("id", "version")
    ):
        allowed.add(f"comment:{pk}:{version}")
    return allowed.issuperset(requirements)
