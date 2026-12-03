"""Tenant scoped persistence of session score-table composition."""
from collections import defaultdict

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import APIException, ValidationError

from apps.domains.lectures.models import Session
from apps.domains.homework_results.models import Homework
from apps.domains.results.utils.session_exam import get_exams_for_session
from apps.domains.results.services.assessment_totals import total_config


class CompositionConflict(APIException):
    status_code = 409
    default_detail = "다른 선생님이 합산 설정을 변경했습니다. 새 설정을 확인하고 다시 저장해 주세요."


def assessment_options(session, tenant):
    exams = [{"exam_id": ex.id, "title": ex.title, "max_score": ex.max_score}
             for ex in get_exams_for_session(session).filter(tenant=tenant)]
    homeworks = [{"homework_id": hw.id, "title": hw.title, "max_score": hw.default_max_score,
                  "grading_mode": hw.grading_mode}
                 for hw in Homework.objects.filter(session=session, tenant=tenant, homework_type="regular")
                 .exclude(meta__removed_from_session_at__isnull=False)
                 .order_by("display_order", "created_at", "id")]
    return exams, homeworks


def _exam_options_by_session(*, tenant, session_ids, parent_visible=False):
    """Use the canonical live exam predicate and ordering for a batch of sessions."""
    from apps.domains.exams.models import Exam
    from apps.support.results.progress_read_dependencies import EXAM_SESSION_ORDERING, live_regular_exam_filter

    exams = {sid: [] for sid in session_ids}
    query = Exam.objects.filter(
        tenant=tenant, sessions__id__in=session_ids, sessions__lecture__tenant=tenant,
        **live_regular_exam_filter(),
    )
    privacy_fields = ("student_rank_published", "student_cohort_size_published") if parent_visible else ()
    if parent_visible:
        query = query.filter(student_results_published=True)
    for row in query.order_by(*EXAM_SESSION_ORDERING).values("sessions__id", "id", "title", "max_score", *privacy_fields):
        exams[row["sessions__id"]].append({
            "exam_id": row["id"], "title": row["title"], "max_score": row["max_score"],
            **{key: row[key] for key in privacy_fields},
        })
    return exams


def _homework_options_by_session(*, tenant, session_ids):
    homeworks = {sid: [] for sid in session_ids}
    for hw in Homework.objects.filter(
        session_id__in=session_ids, session__lecture__tenant=tenant, tenant=tenant, homework_type="regular",
    ).exclude(meta__removed_from_session_at__isnull=False).order_by("display_order", "created_at", "id"):
        homeworks[hw.session_id].append({
            "homework_id": hw.id, "title": hw.title, "max_score": hw.default_max_score,
            "grading_mode": hw.grading_mode,
        })
    return homeworks


def read_total_config(*, session_id, tenant):
    session = get_object_or_404(Session, pk=session_id, lecture__tenant=tenant)
    exams, homeworks = assessment_options(session, tenant)
    return total_config(session, exams, homeworks)


@transaction.atomic
def save_total_config(*, session_id, tenant, payload):
    session = get_object_or_404(Session.objects.select_for_update(), pk=session_id, lecture__tenant=tenant)
    exams, homeworks = assessment_options(session, tenant)
    current = total_config(session, exams, homeworks)
    if payload["expected_version"] != current["version"]:
        raise CompositionConflict()
    for key, allowed in (("exam_ids", {row["exam_id"] for row in exams}),
                         ("homework_ids", {row["homework_id"] for row in homeworks if row["grading_mode"] != "COMPLETION"})):
        values = payload[key]
        if len(values) != len(set(values)) or not set(values).issubset(allowed):
            raise ValidationError({key: "이 차시에 속한 점수형 평가를 중복 없이 선택해 주세요."})
    session.score_totals = {"version": current["version"] + 1,
                            "exam_ids": payload["exam_ids"], "homework_ids": payload["homework_ids"]}
    for key, allowed in (
        ("exam_order", {row["exam_id"] for row in exams}),
        ("homework_order", {row["homework_id"] for row in homeworks}),
    ):
        if key in payload:
            values = payload[key]
            if len(values) != len(set(values)) or set(values) != allowed:
                raise ValidationError({key: "차시 평가 목록이 변경되었습니다. 새 목록을 확인해 주세요."})
            session.score_totals[key] = values
        else:
            session.score_totals[key] = current[key]
    session.save(update_fields=["score_totals", "updated_at"])
    return total_config(session, exams, homeworks)


def student_exam_session_pairs(*, tenant, enrollment_ids):
    """Find unscored sessions through the same roster and target rules as staff."""
    from apps.domains.enrollment.models import Enrollment, SessionEnrollment
    from apps.domains.attendance.models import Attendance
    from apps.support.results.progress_read_dependencies import session_score_enrollment_ids_by_session
    from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session

    authorized = set(Enrollment.objects.filter(
        id__in=enrollment_ids, tenant=tenant, lecture__tenant=tenant,
        student__tenant=tenant, student__deleted_at__isnull=True, status="ACTIVE",
    ).values_list("id", flat=True))
    # Only inspect sessions where the child has a roster record, rather than
    # every historical session in each lecture. The canonical reader below
    # retains its attendance-first precedence across the entire class.
    scope = {"tenant": tenant, "enrollment_id__in": authorized, "session__lecture__tenant": tenant}
    session_ids = set(SessionEnrollment.objects.filter(**scope).values_list("session_id", flat=True))
    session_ids.update(Attendance.objects.filter(**scope).values_list("session_id", flat=True))
    sessions = list(Session.objects.filter(id__in=session_ids, lecture__tenant=tenant))
    rosters = session_score_enrollment_ids_by_session(tenant=tenant, sessions=sessions)
    exams = _exam_options_by_session(tenant=tenant, session_ids={session.id for session in sessions})
    targets = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session={sid: [row["exam_id"] for row in rows] for sid, rows in exams.items()},
        enrollment_ids_by_session={sid: authorized.intersection(roster) for sid, roster in rosters.items()},
    )
    return {(eid, sid) for sid, pairs in targets.items() for eid, _ in pairs}


def student_session_totals(*, tenant, exam_rows, homework_rows, absent_learning_pairs=frozenset(), session_pairs=frozenset()):
    """Summarize the same first-attempt values already authorized for this child."""
    from apps.domains.results.services.assessment_totals import row_totals
    from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session
    from apps.domains.homework.models import HomeworkAssignment

    pairs = {(int(row["session_id"]), int(row["enrollment_id"]))
             for row in [*exam_rows, *homework_rows] if row.get("session_id") is not None}
    pairs.update((sid, eid) for eid, sid in session_pairs)
    session_ids = {sid for sid, _ in pairs}
    sessions = Session.objects.filter(id__in=session_ids, lecture__tenant=tenant).select_related("lecture").order_by("-order", "-id")
    exams_by_session = _exam_options_by_session(tenant=tenant, session_ids=session_ids)
    homeworks_by_session = _homework_options_by_session(tenant=tenant, session_ids=session_ids)
    enrollment_ids_by_session = {}
    for sid, eid in pairs:
        enrollment_ids_by_session.setdefault(sid, set()).add(eid)
    targets_by_session = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session={sid: [row["exam_id"] for row in rows] for sid, rows in exams_by_session.items()},
        enrollment_ids_by_session=enrollment_ids_by_session,
    )
    exam_lookup = {(row["enrollment_id"], row["exam_id"]): row for row in exam_rows}
    homework_targets = set(HomeworkAssignment.objects.filter(
        tenant=tenant, session_id__in=session_ids,
        enrollment_id__in={pair[1] for pair in pairs}, enrollment__tenant=tenant,
        homework__tenant=tenant,
    ).values_list("session_id", "enrollment_id", "homework_id"))
    homework_by_pair = defaultdict(list)
    for row in homework_rows:
        session_id = row.get("session_id")
        if session_id is not None:
            homework_by_pair[(session_id, row["enrollment_id"])].append(row)
    # Match the administrator's absent-row retention: persisted submissions,
    # attempts, and correction rows are evidence even before a Result exists.
    activity_pairs = set()
    correction_keys = set()
    if absent_learning_pairs:
        from apps.domains.submissions.models import Submission
        from apps.domains.results.models import ExamAttempt
        from apps.domains.progress.models import AssessmentCorrection
        from apps.domains.exams.models import Exam
        absent_scope = {(eid, sid) for eid, sid in absent_learning_pairs if (sid, eid) in pairs}
        enrollment_ids = {eid for eid, _ in absent_scope}
        session_ids = {sid for _, sid in absent_scope}
        live_exam_ids = Exam.objects.filter(tenant=tenant, sessions__id__in=session_ids,
                                            is_active=True, exam_type="regular").values("id")
        activity_pairs.update(Submission.objects.filter(
            target_id__in=live_exam_ids, tenant=tenant, enrollment_id__in=enrollment_ids, enrollment__tenant=tenant,
            target_type="exam",
        ).values_list("enrollment_id", "target_id"))
        activity_pairs.update(ExamAttempt.objects.filter(
            enrollment_id__in=enrollment_ids, enrollment__tenant=tenant, exam__tenant=tenant,
            exam_id__in=live_exam_ids,
        ).values_list("enrollment_id", "exam_id"))
        correction_keys.update(AssessmentCorrection.objects.filter(
            tenant=tenant, session_id__in=session_ids, enrollment_id__in=enrollment_ids,
            enrollment__tenant=tenant, source_type="exam",
        ).values_list("enrollment_id", "session_id", "source_id"))
    summaries = []
    for session in sessions:
        exams, homeworks = exams_by_session[session.id], homeworks_by_session[session.id]
        config = total_config(session, exams, homeworks)
        enrollment_ids = enrollment_ids_by_session[session.id]
        targets = targets_by_session[session.id]
        meta = {"exams": exams, "homeworks": homeworks, "total_config": config}
        for enrollment_id in enrollment_ids:
            exam_entries = []
            for exam in exams:
                result = exam_lookup.get((enrollment_id, exam["exam_id"]))
                if (enrollment_id, exam["exam_id"]) not in targets:
                    continue
                if (result is None and (enrollment_id, session.id) in absent_learning_pairs
                        and (enrollment_id, exam["exam_id"]) not in activity_pairs
                        and (enrollment_id, session.id, exam["exam_id"]) not in correction_keys):
                    continue
                exam_entries.append({"exam_id": exam["exam_id"], "block": {
                    "score": result.get("total_score") if result else None,
                    "grading_status": result.get("grading_status") if result else None,
                    "is_provisional": result.get("is_provisional", False) if result else False,
                    "meta": {"status": result.get("meta_status")} if result else {},
                }})
            homework_entries = [{"homework_id": row["homework_id"], "block": {
                "score": row.get("score"),
                "meta": {"status": "NOT_SUBMITTED" if row.get("submission_state") == "NOT_SUBMITTED" else ""},
            }} for row in homework_by_pair.get((session.id, enrollment_id), ())
                if (session.id, enrollment_id, row["homework_id"]) in homework_targets]
            summaries.append({
                "session_id": session.id, "lecture_id": session.lecture_id,
                "session_title": session.title or session.display_label, "lecture_title": session.lecture.title,
                **row_totals(meta, {"exams": exam_entries, "homeworks": homework_entries}),
            })
    return summaries
