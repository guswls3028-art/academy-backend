"""Read the same assignment, attendance and grading state as the lesson's editors."""
from django.db.models import F, Q

from apps.domains.results.services.omr_subjective_completion import omr_subjective_completion_states
from apps.domains.results.utils.result_queries import latest_results_for_targets_per_enrollment
from apps.domains.results.utils.session_exam import get_exams_for_session
from apps.support.attendance.learning_todo_eligibility import attendance_status_is_learning_todo_eligible
from apps.support.lectures.schedule_queries import schedule_enrollment_ids, session_work_students
from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session
from apps.support.results.progress_read_dependencies import session_score_enrollment_ids


def _grading(*, tenant, session, students):
    if not students:
        return []
    exams = dict(get_exams_for_session(session).filter(tenant=tenant).values_list("id", "title"))
    if not exams:
        return []
    # Attendance takes precedence over session enrollment across the whole class,
    # before restricting to the selected day. A blank score is not pending grading.
    enrolled = set(session_score_enrollment_ids(tenant=tenant, session=session)).intersection(students)
    if not enrolled:
        return []
    results = list(latest_results_for_targets_per_enrollment(
        target_type="exam", target_ids=exams,
    ).filter(
        Q(attempt__meta__status__isnull=True) | ~Q(attempt__meta__status="NOT_SUBMITTED"),
        enrollment_id__in=enrolled, attempt__enrollment_id=F("enrollment_id"), attempt__exam_id=F("target_id"),
    ))
    if not results:
        return []
    targets = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session={session.id: exams}, enrollment_ids_by_session={session.id: enrolled},
    )[session.id]
    results = [row for row in results if (row.enrollment_id, row.target_id) in targets]
    states = omr_subjective_completion_states(results)
    tasks = []
    for row in results:
        state = states.get(row.id)
        if not state or not state.pending:
            continue
        reason = state.pending_reason
        if not state.scope_valid and not state.objective_pending:
            reason = "unknown"
        tasks.append({
            "enrollment_id": row.enrollment_id, "student_name": students[row.enrollment_id],
            "exam_id": row.target_id, "exam_title": exams[row.target_id], "reason": reason,
            **({"submission_id": state.submission_id} if reason == "manual_review_required" else {}),
        })
    return sorted(tasks, key=lambda t: (t["student_name"], t["enrollment_id"], t["exam_id"]))


def session_work_roster(*, tenant, session, schedule):
    schedule_ids = schedule_enrollment_ids(tenant=tenant, session_id=session.pk, value=schedule)
    rows = session_work_students(tenant=tenant, session=session, schedule_ids=schedule_ids)
    unset, students = [], {}
    for enrollment_id, name, mark_id, status in rows:
        if status == "UNSET" and mark_id is not None:
            unset.append({"enrollment_id": enrollment_id, "student_name": name, "attendance_id": mark_id})
        if attendance_status_is_learning_todo_eligible(status):
            students[enrollment_id] = name
    return {
        "lecture_id": session.lecture_id, "session_id": session.pk,
        "schedule_id": int(schedule) if schedule is not None else None,
        "unset": unset, "grading": _grading(tenant=tenant, session=session, students=students),
    }
