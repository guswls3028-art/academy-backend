"""Tenant-scoped teaching roster and assessment sources for the weekly guide."""

from collections import defaultdict
from datetime import timedelta

from django.db.models import F, Q

from apps.domains.enrollment.models import Enrollment
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import HomeworkScore
from apps.domains.lectures.models import Session, SessionScheduleMembership
from apps.domains.lectures.services.schedules import schedule_enrollment_ids
from apps.domains.results.models import ParentAssessmentComment
from apps.domains.results.services.student_rank_visibility import student_rank_visibility_payload
from apps.domains.results.utils.ranking import _competition_rank, compute_exam_rankings_batch
from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session
from apps.support.results.progress_read_dependencies import (
    session_score_enrollment_ids_by_session,
)
from apps.support.results.score_total_dependencies import _exam_options_by_session, _homework_options_by_session


def visible_students(tenant, session, schedule):
    students = (
        Enrollment.objects.filter(
            tenant=tenant,
            lecture=session.lecture,
            status="ACTIVE",
            student__tenant=tenant,
            student__deleted_at__isnull=True,
            session_enrollments__tenant=tenant,
            session_enrollments__session=session,
        )
        .select_related("student")
        .order_by("student__name", "id")
    )
    subset = schedule_enrollment_ids(tenant=tenant, session_id=session.id, value=schedule)
    return students if subset is None else students.filter(id__in=subset)


def session_assessments(tenant, session, selected):
    """Batch all assessment queries; membership and comparison groups apply per session."""
    sessions = [session]
    teaching_dates = list(session.schedules.values_list("date", flat=True))
    if session.date:
        teaching_dates.append(session.date)
    if teaching_dates:
        earliest = min(teaching_dates)
        first = earliest - timedelta(days=earliest.weekday(), weeks=3)
        last = max(teaching_dates)
        history = (
            Session.objects.filter(
                lecture_id=session.lecture_id,
                lecture__tenant=tenant,
                section_id=session.section_id,
            )
            .exclude(pk=session.pk)
            .filter(Q(date__range=(first, last)) | Q(schedules__date__range=(first, last)))
        )
        sessions += list(history.order_by("date", "order", "id").distinct())
    session_ids = [s.pk for s in sessions]
    rosters = session_score_enrollment_ids_by_session(tenant=tenant, sessions=sessions)
    valid = set(
        Enrollment.objects.filter(
            tenant=tenant,
            lecture_id=session.lecture_id,
            student__tenant=tenant,
            status="ACTIVE",
            student__deleted_at__isnull=True,
            pk__in=set().union(*rosters.values()),
        ).values_list("id", flat=True)
    )
    for sid in session_ids:
        rosters[sid].intersection_update(valid)
    exams = _exam_options_by_session(tenant=tenant, session_ids=session_ids, parent_visible=True)
    exam_ids = {sid: [ex["exam_id"] for ex in options] for sid, options in exams.items()}
    targets = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session=exam_ids, enrollment_ids_by_session=rosters
    )
    maxima = {}
    rankings = compute_exam_rankings_batch(
        tenant=tenant,
        exam_ids=list(set().union(*exam_ids.values())),
        cohort_enrollment_ids=valid,
        maxima=maxima,
    )
    schedules = {
        (sid, eid): (group, day)
        for sid, eid, group, day in SessionScheduleMembership.objects.filter(
            schedule__session_id__in=session_ids,
            schedule__session__lecture__tenant=tenant,
            session_enrollment__session_id=F("schedule__session_id"),
            session_enrollment__tenant=tenant,
            session_enrollment__enrollment_id__in=valid,
        ).values_list("schedule__session_id", "session_enrollment__enrollment_id", "schedule_id", "schedule__date")
    }
    dates = {eid: schedules.get((session.pk, eid), (None, session.date))[1] for eid in selected}
    comment_rows = list(
        ParentAssessmentComment.objects.filter(
            tenant=tenant,
            session=session,
            enrollment_id__in=selected,
        )
        .exclude(text="")
        .values_list("enrollment_id", "assessment_kind", "assessment_id", "text", "id", "version")
    )
    comments = {(eid, kind, aid): text for eid, kind, aid, text, _, _ in comment_rows}
    current = defaultdict(list)
    trend_exams = {}
    disclosures = defaultdict(set)
    for item in sessions:
        sid = item.pk
        for exam in exams[sid]:
            aid = exam["exam_id"]
            grouped = defaultdict(list)
            for eid, target in targets[sid]:
                if target != aid or eid not in rankings.get(aid, {}):
                    continue
                group = schedules.get((sid, eid), (None, None))[0]
                grouped[group].append({"enrollment_id": eid, "total_score": rankings[aid][eid]["ranking_score"]})
            local = {eid: value for rows in grouped.values() for eid, value in _competition_rank(rows).items()}
            for eid in selected.intersection(rosters[sid]):
                if (eid, aid) not in targets[sid]:
                    continue
                rank = local.get(eid, {})
                maximum = maxima.get((aid, eid)) or exam["max_score"]
                day = schedules.get((sid, eid), (None, item.date))[1]
                anchored = bool(
                    day
                    and dates[eid]
                    and (day, item.order) <= (dates[eid], session.order)
                    and (dates[eid] - timedelta(days=dates[eid].weekday(), weeks=3)) <= day
                )
                if rank:
                    rank = {
                        "ranking_score": rank["ranking_score"],
                        **student_rank_visibility_payload(
                            rank,
                            rank_published=exam["student_rank_published"],
                            cohort_size_published=exam["student_cohort_size_published"],
                        ),
                    }
                comment = comments.get((eid, "exam", aid), "")
                current_record = sid == session.pk and bool(rank or comment)
                ident = f"exam:{sid}:{aid}"
                group = schedules.get((sid, eid), (None, None))[0] or 0
                if rank and anchored and maximum:
                    # A result belongs to an exam and enrollment even when the exam spans several lessons.
                    occurrence = (day, item.order, sid)
                    previous = trend_exams.get((eid, aid))
                    if previous is None or occurrence < previous[0]:
                        entry = (exam["title"], rank["ranking_score"], maximum, rank["percentile"])
                        trend_exams[eid, aid] = (occurrence, entry, ident, group)
                if current_record:
                    disclosures[eid].add(ident)
                    if rank.get("rank") is not None:
                        disclosures[eid].add(f"{ident}:rank:{group}")
                    if rank.get("cohort_size") is not None:
                        disclosures[eid].add(f"{ident}:size:{group}")
                    current[eid].append(
                        {
                            "kind": "시험",
                            "title": exam["title"],
                            "max_score": maximum,
                            "statistics": rank,
                            "comment": comment,
                        }
                    )

    weeks = defaultdict(lambda: defaultdict(list))
    for (eid, _exam_id), (occurrence, entry, ident, group) in trend_exams.items():
        day = occurrence[0]
        weeks[eid][day - timedelta(days=day.weekday())].append(entry)
        disclosures[eid].add(ident)
        if entry[3] is not None:
            disclosures[eid].update((f"{ident}:rank:{group}", f"{ident}:size:{group}"))

    homeworks = _homework_options_by_session(tenant=tenant, session_ids=[session.pk])[session.pk]
    hwids = [hw["homework_id"] for hw in homeworks]
    hw_targets = set(
        HomeworkAssignment.objects.filter(
            tenant=tenant,
            session=session,
            homework_id__in=hwids,
            enrollment_id__in=rosters[session.pk],
        ).values_list("enrollment_id", "homework_id")
    )
    hw_scores = {
        (eid, hid): (score, maximum, meta or {})
        for eid, hid, score, maximum, meta in HomeworkScore.objects.filter(
            session=session,
            homework_id__in=hwids,
            enrollment_id__in=rosters[session.pk],
            attempt_index=1,
        ).values_list("enrollment_id", "homework_id", "score", "max_score", "meta")
    }
    for hw in homeworks:
        aid = hw["homework_id"]
        for eid in selected:
            if (eid, aid) in hw_targets:
                score = hw_scores.get((eid, aid))
                statistics = {}
                status = (
                    {"NOT_SUBMITTED": "미제출", "VIDEO_MAKEUP": "영상 보강"}.get(score[2].get("status"))
                    if score
                    else None
                )
                if not status and hw["grading_mode"] == "COMPLETION" and score and score[0] is not None:
                    status = "완료" if score[0] else "미완료"
                if not status and score and score[0] is not None:
                    status = "채점 완료"
                    statistics = {"ranking_score": score[0]}
                comment = comments.get((eid, "homework", aid), "")
                if not status and not comment:
                    continue
                disclosures[eid].add(f"homework:{session.pk}:{aid}")
                current[eid].append(
                    {
                        "kind": "과제",
                        "title": hw["title"],
                        "statistics": statistics,
                        "status": status,
                        "max_score": score[1] if score and score[1] else hw["max_score"],
                        "comment": comment,
                    }
                )
    for eid, kind, aid, _, pk, version in comment_rows:
        if f"{kind}:{session.pk}:{aid}" in disclosures[eid]:
            disclosures[eid].add(f"comment:{pk}:{version}")
    return current, weeks, dates, disclosures
