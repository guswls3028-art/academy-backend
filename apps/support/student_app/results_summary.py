"""Student-app result read models."""

from __future__ import annotations

from math import isfinite
from typing import Any

from django.db.models import F, Max, Prefetch
from django.utils import timezone

from apps.domains.enrollment.selectors import learning_history_enrollments_for_student
from apps.domains.exams.models import Exam
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.results.models.homework_inspection import HomeworkInspection
from apps.support.results.parent_comment_dependencies import parent_comment_titles
from apps.domains.homework_results.models import HomeworkScore
from apps.support.homework_results.grade_scale import homework_grade_label
from apps.support.exams.online_access import in_person_exam_ids
from apps.domains.submissions.models import Submission
from apps.core.services.student_grade_report_layout import (
    get_student_grade_report_layout,
)
from apps.domains.progress.models import AssessmentCorrection
from apps.domains.results.services.student_result_service import get_my_exam_result_data
from apps.domains.results.services.assessment_correction_status import (
    assessment_correction_payload,
    exam_correction_fingerprint,
)
from apps.domains.results.utils.ranking import compute_exam_rankings_batch
from apps.domains.results.services.student_rank_visibility import student_rank_visibility_payload
from apps.support.omr.score_shape_batch import request_exam_scoring_details_loader
from apps.support.results.assessment_clinic_status import homework_remediation_keys
from apps.support.results.student_grade_history import (
    build_exam_progression,
    build_student_exam_history,
    empty_exam_summary,
)
from apps.support.results.score_total_dependencies import student_exam_session_pairs, student_session_totals
from apps.support.submissions.dependencies import (
    homework_submission_media_lock_keys,
    homework_submission_snapshot,
)
from apps.support.attendance.learning_todo_eligibility import ineligible_learning_todo_pairs
from apps.support.homework.submission_state import homework_submission_state
from apps.support.student_app.learning_todo_policy import (
    lecture_has_current_learning_todos,
    lecture_is_ongoing,
)


def get_student_exam_result_data(request: Any, exam_id: int, *, tenant: Any):
    return get_my_exam_result_data(request, exam_id, tenant=tenant)


def _empty_result_item_analysis():
    return {
        "total_questions": 0,
        "correct_count": 0,
        "wrong_count": 0,
        "accuracy_rate": None,
        "wrong_question_numbers": [],
    }


def _summarize_grade_result_items(result, *, structure_exam_id: int):
    total = 0
    correct = 0
    wrong_numbers = []

    for item in result.items.all():
        question = getattr(item, "question", None)
        sheet = getattr(question, "sheet", None) if question else None
        if (
            not sheet
            or int(getattr(sheet, "exam_id", 0) or 0) != int(structure_exam_id)
        ):
            continue
        total += 1
        if item.is_correct:
            correct += 1
            continue

        raw_number = getattr(question, "number", None)
        try:
            wrong_numbers.append(int(raw_number))
        except (TypeError, ValueError):
            continue

    wrong_numbers.sort()
    return {
        "total_questions": total,
        "correct_count": correct,
        "wrong_count": max(total - correct, 0),
        "accuracy_rate": round((correct / total) * 100, 1) if total else None,
        "wrong_question_numbers": wrong_numbers,
    }


def _session_titles(session: Any) -> tuple[str | None, str | None]:
    if not session:
        return None, None
    session_title = getattr(session, "title", None) or getattr(session, "display_label", "")
    lecture = getattr(session, "lecture", None)
    lecture_title = getattr(lecture, "title", None) if lecture else None
    return session_title, lecture_title


def _homework_session_metadata(session: Any) -> dict[str, Any]:
    if not session:
        return {
            "session_id": None,
            "session_order": None,
            "session_regular_order": None,
            "session_type": None,
            "lecture_id": None,
            "lecture_color": None,
            "lecture_chip_label": None,
        }
    lecture = getattr(session, "lecture", None)
    return {
        "session_id": int(session.id),
        "session_order": int(session.order),
        "session_regular_order": (
            int(session.regular_order)
            if getattr(session, "regular_order", None) is not None
            else None
        ),
        "session_type": getattr(session, "session_type", None),
        "lecture_id": int(session.lecture_id),
        "lecture_color": getattr(lecture, "color", None) if lecture else None,
        "lecture_chip_label": getattr(lecture, "chip_label", None) if lecture else None,
    }


def _homework_history_sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
    session_order = row.get("session_order")
    return (
        (row.get("lecture_title") or "").casefold(),
        session_order is None,
        -(int(session_order) if session_order is not None else 0),
        int(row.get("display_order") or 0),
        -int(row["homework_id"]),
    )


def _default_homework_max_score(homework: Any) -> float | None:
    meta = getattr(homework, "meta", None) or {}
    if not isinstance(meta, dict):
        return None
    default_max_score = meta.get("default_max_score")
    if default_max_score is None:
        return None
    try:
        value = float(default_max_score)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) and value > 0 else None


def _safe_homework_number(value: Any, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    minimum_ok = parsed > 0 if positive else parsed >= 0
    return parsed if isfinite(parsed) and minimum_ok else None


def build_student_grades_summary(
    *, tenant: Any, student: Any, include_grade_board_details: bool = True,
    include_learning_todo_eligibility: bool = False,
) -> dict[str, Any]:
    """Build authorized grade rows, with report and rollup details for the grade board."""
    today = timezone.localdate()
    history_enrollments = list(
        learning_history_enrollments_for_student(
            tenant=tenant,
            student=student,
        ).order_by("lecture_id")
    )
    enrollment_ids = [int(enrollment.id) for enrollment in history_enrollments]
    lecture_active_by_enrollment = {
        int(enrollment.id): lecture_is_ongoing(enrollment.lecture, today=today)
        for enrollment in history_enrollments
    }
    if not enrollment_ids:
        if not include_grade_board_details:
            return {"exams": [], "homeworks": []}
        return {
            "exams": [],
            "homeworks": [],
            "exam_trend": [],
            "exam_summary": empty_exam_summary(),
            "lecture_options": [],
            "report_layout": get_student_grade_report_layout(tenant=tenant),
        }

    totals_exam_rows = []
    load_scoring_details = request_exam_scoring_details_loader()
    exam_list, _, _ = build_student_exam_history(
        tenant=tenant,
        enrollment_ids=enrollment_ids,
        published_results_only=True,
        totals_rows=totals_exam_rows,
        scoring_details_loader=load_scoring_details,
    )
    pending_exam_keys = set(
        Submission.objects.filter(
            tenant=tenant,
            enrollment_id__in=enrollment_ids,
            enrollment__tenant=tenant,
            target_type=Submission.TargetType.EXAM,
            target_id__in=[int(exam["exam_id"]) for exam in exam_list],
            status__in=[
                Submission.Status.SUBMITTED,
                Submission.Status.DISPATCHED,
                Submission.Status.EXTRACTING,
                Submission.Status.ANSWERS_READY,
                Submission.Status.GRADING,
            ],
        ).values_list("enrollment_id", "target_id")
    ) if exam_list else set()
    ready_exams = [
        exam
        for exam in exam_list
        if exam.get("grading_status") != "subjective_pending"
        and not exam.get("is_provisional")
    ]
    exam_ids = [int(exam["exam_id"]) for exam in ready_exams]
    result_ids = [int(exam["_result_id"]) for exam in ready_exams]
    structure_exam_id_by_result_id = {
        int(exam["_result_id"]): int(exam["_structure_exam_id"])
        for exam in ready_exams
    }
    result_analysis_map = {}
    if result_ids:
        from apps.domains.results.models import Result, ResultItem

        result_rows = list(
            Result.objects
            .filter(id__in=result_ids)
            .prefetch_related(Prefetch(
                "items",
                # This request-local cache serves only analysis and correction fingerprints.
                # Keep their fields and relation keys; omit wide crop/region and sheet data.
                queryset=ResultItem.objects.select_related("question__sheet").only(
                    "id", "result_id", "question_id", "answer", "is_correct",
                    "include_in_wrong_note", "score", "max_score", "question__id",
                    "question__number", "question__sheet_id", "question__sheet__id",
                    "question__sheet__exam_id",
                ),
            ))
        )
        result_by_id = {int(result.id): result for result in result_rows}
        result_analysis_map = {
            int(result.id): _summarize_grade_result_items(
                result,
                structure_exam_id=structure_exam_id_by_result_id[int(result.id)],
            )
            for result in result_rows
        }
    else:
        result_by_id = {}

    correction_map = {}
    correction_session_ids = [
        int(exam["session_id"])
        for exam in ready_exams
        if exam.get("session_id") is not None
    ]
    if correction_session_ids and exam_ids:
        correction_map = {
            (
                int(correction.enrollment_id),
                int(correction.session_id),
                int(correction.source_id),
            ): correction
            for correction in AssessmentCorrection.objects.filter(
                tenant=tenant,
                enrollment_id__in=enrollment_ids,
                session_id__in=correction_session_ids,
                source_type=AssessmentCorrection.SourceType.EXAM,
                source_id__in=exam_ids,
            )
        }

    exam_rank_visibility = {
        int(exam_id): (bool(rank_published), bool(cohort_size_published))
        for exam_id, rank_published, cohort_size_published in Exam.objects.filter(
            tenant=tenant,
            id__in=exam_ids,
        ).values_list(
            "id",
            "student_rank_published",
            "student_cohort_size_published",
        )
    }
    exam_rank_maps = compute_exam_rankings_batch(
        exam_ids=[exam_id for exam_id, visibility in exam_rank_visibility.items() if any(visibility)],
        enrollment_ids=enrollment_ids,
        tenant=tenant,
        scoring_details_loader=load_scoring_details,
    )

    in_person_exams = in_person_exam_ids(
        tenant=tenant, student=student, exam_ids=[int(row["exam_id"]) for row in exam_list],
    )
    for exam in exam_list:
        result_id = int(exam.pop("_result_id"))
        exam.pop("_structure_exam_id")
        current_exam_max_score = float(exam.pop("_current_max_score"))
        exam_id = int(exam["exam_id"])
        enrollment_id = int(exam["enrollment_id"])
        exam["submission_pending"] = (enrollment_id, exam_id) in pending_exam_keys
        exam["online_allowed"] = exam_id not in in_person_exams
        if exam.get("grading_status") == "subjective_pending" or exam.get("is_provisional"):
            exam.update({
                "rank": None,
                "percentile": None,
                "cohort_size": None,
                "cohort_avg": None,
                "total_questions": 0,
                "correct_count": 0,
                "wrong_count": 0,
                "accuracy_rate": None,
                "wrong_question_numbers": [],
                "correction_status": None,
                "teacher_resolved": False,
                "lecture_active": lecture_active_by_enrollment.get(
                    enrollment_id,
                    False,
                ),
            })
            continue
        rank_info = exam_rank_maps.get(exam_id, {}).get(enrollment_id, {})
        rank_published, cohort_size_published = exam_rank_visibility.get(
            exam_id,
            (False, False),
        )
        rank_payload = student_rank_visibility_payload(
            rank_info,
            rank_published=rank_published,
            cohort_size_published=cohort_size_published,
        )
        item_analysis = result_analysis_map.get(result_id) or _empty_result_item_analysis()
        session_id = exam.get("session_id")
        correction = correction_map.get((
            enrollment_id,
            int(session_id),
            exam_id,
        )) if session_id is not None else None
        score = exam.get("total_score")
        result = result_by_id.get(result_id)
        source_fingerprint = None
        if (
            result is not None
            and correction is not None
            and correction.completed
            and correction.source_fingerprint
            and score is not None
            and 0 < current_exam_max_score
            and score < current_exam_max_score
        ):
            source_fingerprint = exam_correction_fingerprint(
                result=result,
                items=result.items.all(),
                current_max_score=current_exam_max_score,
            )
        correction_payload = assessment_correction_payload(
            source_type=AssessmentCorrection.SourceType.EXAM,
            score=score,
            max_score=current_exam_max_score,
            source_fingerprint=source_fingerprint,
            correction=correction,
        )
        exam.update({
            **rank_payload,
            "total_questions": item_analysis["total_questions"],
            "correct_count": item_analysis["correct_count"],
            "wrong_count": item_analysis["wrong_count"],
            "accuracy_rate": item_analysis["accuracy_rate"],
            "wrong_question_numbers": item_analysis["wrong_question_numbers"],
            "correction_status": correction_payload["correction_status"],
            "teacher_resolved": correction_payload["teacher_resolved"],
            "lecture_active": lecture_active_by_enrollment.get(enrollment_id, False),
        })
    homework_scores = (
        HomeworkScore.objects.filter(
            enrollment_id__in=enrollment_ids,
            enrollment__tenant=tenant,
            homework__tenant=tenant,
            session__lecture__tenant=tenant,
            session__lecture_id=F("enrollment__lecture_id"),
            homework__session_id=F("session_id"),
            attempt_index=1,
        )
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .exclude(session__lecture__is_system=True)
        .select_related("homework", "session", "session__lecture")
        .order_by("-updated_at")
    )
    assigned_homeworks = list(
        HomeworkAssignment.objects
        .filter(
            tenant=tenant,
            enrollment_id__in=enrollment_ids,
            enrollment__tenant=tenant,
            homework__tenant=tenant,
            session__lecture__tenant=tenant,
            session__lecture_id=F("enrollment__lecture_id"),
            homework__session_id=F("session_id"),
        )
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .exclude(session__lecture__is_system=True)
        .select_related("homework", "session", "session__lecture")
        .order_by("-homework__updated_at", "-homework_id")
    )
    exam_session_pairs = student_exam_session_pairs(tenant=tenant, enrollment_ids=enrollment_ids)
    learning_pairs = exam_session_pairs | {
        (int(assignment.enrollment_id), int(assignment.session_id))
        for assignment in assigned_homeworks
    } | {
        (int(score.enrollment_id), int(score.session_id))
        for score in homework_scores
    } | {
        (int(exam["enrollment_id"]), int(exam["session_id"]))
        for exam in totals_exam_rows if exam.get("session_id") is not None
    }
    absent_learning_pairs = ineligible_learning_todo_pairs(
        tenant=tenant, enrollment_session_pairs=learning_pairs,
    )
    assigned_homework_ids = {assignment.homework_id for assignment in assigned_homeworks}
    homework_ids = list(
        {score.homework_id for score in homework_scores} | assigned_homework_ids
    )
    remediated_homework_keys, teacher_completed_homework_keys = homework_remediation_keys(
        tenant=tenant, enrollment_ids=enrollment_ids, homework_ids=homework_ids,
    )
    from apps.support.submissions.homework_acceptance import homework_accepted_keys

    accepted_homework_keys = homework_accepted_keys(
        tenant=tenant, enrollment_ids=enrollment_ids, homework_ids=homework_ids,
    )
    submissions = homework_submission_snapshot(
        tenant=tenant,
        enrollment_ids=enrollment_ids,
        homework_ids=homework_ids,
    )
    submitted_revisions = submissions.revisions
    submission_media_lock_keys = homework_submission_media_lock_keys(
        tenant=tenant,
        enrollment_ids=enrollment_ids,
        homework_ids=homework_ids,
    )
    homework_retake_counts = {}
    if homework_ids and enrollment_ids:
        for row in (
            HomeworkScore.objects
            .filter(
                homework_id__in=homework_ids,
                enrollment_id__in=enrollment_ids,
                enrollment__tenant=tenant,
                homework__tenant=tenant,
                session__lecture__tenant=tenant,
                session__lecture_id=F("enrollment__lecture_id"),
                homework__session_id=F("session_id"),
            )
            .values("homework_id", "enrollment_id")
            .annotate(max_attempt=Max("attempt_index"))
        ):
            homework_retake_counts[(row["enrollment_id"], row["homework_id"])] = row["max_attempt"]

    shared_inspections = {}
    if (include_grade_board_details or include_learning_todo_eligibility) and assigned_homework_ids:
        inspections = list(HomeworkInspection.objects.filter(
            tenant=tenant, enrollment_id__in=enrollment_ids, homework_id__in=assigned_homework_ids,
        ).exclude(solved__isnull=True, feedback="").select_related("session__lecture"))
        visible = parent_comment_titles(tenant=tenant, student=student, comments=inspections)
        shared_inspections = {
            (row.homework_id, row.session_id, row.enrollment_id): {
                "solved": row.solved, "total": row.total, "feedback": row.feedback,
            } for row in inspections if row.pk in visible
        }
    homework_list = []
    seen_homework_key = set()
    unscored_reviewed_revisions = {}
    video_makeup_keys = set()
    for score in homework_scores:
        safe_score = _safe_homework_number(score.score)
        if safe_score is None:
            meta = score.meta if isinstance(score.meta, dict) else {}
            key = (score.homework_id, score.session_id, score.enrollment_id)
            if meta.get("status") == HomeworkScore.MetaStatus.NOT_SUBMITTED:
                unscored_reviewed_revisions[key] = score.reviewed_submission_revision
            elif meta.get("status") == HomeworkScore.MetaStatus.VIDEO_MAKEUP:
                video_makeup_keys.add(key)
            continue
        key = (score.homework_id, score.session_id, score.enrollment_id)
        if key in seen_homework_key:
            continue
        seen_homework_key.add(key)
        session_title, lecture_title = _session_titles(score.session)

        is_pass_1st = bool(score.passed)
        teacher_accepted = key in accepted_homework_keys
        remediated = key in remediated_homework_keys
        submission_key = (score.enrollment_id, score.homework_id)
        media_locked = submission_key in submission_media_lock_keys
        max_attempt = homework_retake_counts.get(submission_key, 1)

        if is_pass_1st or teacher_accepted:
            achievement = "PASS"
        elif remediated:
            achievement = "REMEDIATED"
        else:
            achievement = "FAIL"

        submitted_revision = submitted_revisions.get(submission_key)
        submission_state = homework_submission_state(
            reviewed=remediated or media_locked,
            submitted_revision=submitted_revision,
            reviewed_revision=score.reviewed_submission_revision,
        )

        effective_max = _safe_homework_number(score.max_score, positive=True)
        if effective_max is None and score.homework:
            effective_max = _default_homework_max_score(score.homework)
        label = homework_grade_label(score.homework, score)
        session_metadata = _homework_session_metadata(score.session)

        homework_list.append({
            "homework_id": score.homework_id,
            "enrollment_id": score.enrollment_id,
            "title": score.homework.title if score.homework else f"과제 #{score.homework_id}",
            "score": safe_score,
            "max_score": effective_max,
            "grade_label": label,
            "grade_max_score": score.homework.default_max_score if label is not None else None,
            "passed": is_pass_1st or teacher_accepted,
            "teacher_accepted": teacher_accepted,
            "achievement": achievement,
            "submission_state": submission_state,
            "teacher_resolved": key in teacher_completed_homework_keys,
            "submission_media_locked": media_locked,
            "retake_count": max_attempt,
            **({"practice_inspection": shared_inspections[key]} if key in shared_inspections else {}),
            "grading_mode": score.homework.grading_mode,
            "display_order": score.homework.display_order,
            "session_title": session_title,
            "lecture_title": lecture_title,
            "recorded_at": score.updated_at.isoformat(),
            "lecture_active": lecture_active_by_enrollment.get(score.enrollment_id, False),
            **session_metadata,
        })

    for assignment in assigned_homeworks:
        homework = assignment.homework
        session = assignment.session
        key = (assignment.homework_id, assignment.session_id, assignment.enrollment_id)
        if key in seen_homework_key:
            continue
        seen_homework_key.add(key)

        effective_max = _default_homework_max_score(homework)
        assignment_session_title, assignment_lecture_title = _session_titles(session)
        submission_key = (assignment.enrollment_id, assignment.homework_id)
        submitted_revision = submitted_revisions.get(submission_key)
        media_locked = submission_key in submission_media_lock_keys
        remediated = key in remediated_homework_keys
        teacher_accepted = key in accepted_homework_keys
        submission_state = homework_submission_state(
            reviewed=remediated or media_locked,
            submitted_revision=submitted_revision,
            reviewed_revision=unscored_reviewed_revisions.get(key),
        )
        awaiting_review = submission_state == "awaiting_review"
        video_makeup = key in video_makeup_keys and not (remediated or teacher_accepted)
        if (
            (int(assignment.enrollment_id), int(assignment.session_id)) in absent_learning_pairs
            and submission_key not in submitted_revisions
            and not media_locked
            and submission_key not in homework_retake_counts
            and key not in unscored_reviewed_revisions
            and key not in shared_inspections
            and not video_makeup
            and not remediated
        ):
            continue
        session_metadata = _homework_session_metadata(session)

        homework_list.append({
            "homework_id": assignment.homework_id,
            "enrollment_id": assignment.enrollment_id,
            "title": homework.title if homework else f"과제 #{assignment.homework_id}",
            "score": None,
            "max_score": effective_max,
            "grade_label": None,
            "grade_max_score": None,
            "passed": True if teacher_accepted else None if awaiting_review or video_makeup else False,
            "teacher_accepted": teacher_accepted,
            "achievement": (
                "PASS" if teacher_accepted else
                "REMEDIATED" if remediated
                else None if awaiting_review or video_makeup else "NOT_SUBMITTED"
            ),
            "inspection_status": HomeworkScore.MetaStatus.VIDEO_MAKEUP if video_makeup else None,
            "submission_state": submission_state,
            "teacher_resolved": key in teacher_completed_homework_keys,
            "submission_media_locked": media_locked,
            "retake_count": 0,
            **({"practice_inspection": shared_inspections[key]} if key in shared_inspections else {}),
            "grading_mode": homework.grading_mode,
            "display_order": homework.display_order,
            "session_title": assignment_session_title,
            "lecture_title": assignment_lecture_title,
            "recorded_at": assignment.created_at.isoformat(),
            "lecture_active": lecture_active_by_enrollment.get(assignment.enrollment_id, False),
            **session_metadata,
        })

    if submissions.weekly_ids is not None:
        for row in homework_list:
            row["is_weekly_omr"] = row["homework_id"] in submissions.weekly_ids
    homework_list.sort(key=_homework_history_sort_key)

    if not include_grade_board_details and not include_learning_todo_eligibility:
        return {"exams": exam_list, "homeworks": homework_list}
    current_todos_by_enrollment = {
        int(enrollment.id): lecture_has_current_learning_todos(enrollment.lecture, today=today)
        for enrollment in history_enrollments
    }
    active_exam_ids = set(Exam.objects.filter(
        tenant=tenant, id__in=[exam["exam_id"] for exam in exam_list],
        is_active=True, exam_type=Exam.ExamType.REGULAR,
    ).values_list("id", flat=True)) if exam_list else set()
    for row in exam_list + homework_list:
        pair = (int(row["enrollment_id"]), row.get("session_id"))
        row["learning_todo_eligible"] = bool(
            current_todos_by_enrollment.get(pair[0], False)
            and pair in learning_pairs
            and pair not in absent_learning_pairs
            and ("exam_id" not in row or row["exam_id"] in active_exam_ids)
        )

    if not include_grade_board_details:
        return {"exams": exam_list, "homeworks": homework_list}

    exam_trend, exam_summary = build_exam_progression(exam_list)
    lecture_options = [
        {
            "id": int(enrollment.lecture_id),
            "title": enrollment.lecture.title,
            "color": enrollment.lecture.color,
            "chip_label": enrollment.lecture.chip_label,
            "is_active": lecture_active_by_enrollment[int(enrollment.id)],
        }
        for enrollment in history_enrollments
    ]

    return {
        "exams": exam_list,
        "homeworks": homework_list,
        "session_totals": student_session_totals(tenant=tenant, exam_rows=totals_exam_rows, homework_rows=homework_list,
                                                absent_learning_pairs=absent_learning_pairs, session_pairs=exam_session_pairs),
        "exam_trend": exam_trend,
        "exam_summary": exam_summary,
        "lecture_options": lecture_options,
        "labels": {
            "pass": (getattr(tenant, "pass_label", None) or "").strip(),
            "fail": (getattr(tenant, "fail_label", None) or "").strip(),
        },
        "report_layout": get_student_grade_report_layout(tenant=tenant),
    }
