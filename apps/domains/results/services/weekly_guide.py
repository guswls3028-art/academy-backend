from datetime import timedelta

from rest_framework.exceptions import APIException, ValidationError
from django.db.models import Max

from apps.domains.results.models.weekly_guide import WeeklyGuide, WeeklyGuideStudent, WeeklyGuidePublication
from apps.support.results.weekly_guide_dependencies import visible_students, session_assessments

COMMON_FIELDS = ("this_lesson", "this_exam", "this_homework", "next_lesson", "next_exam", "next_homework")
DIMENSIONS = ("이해", "응용", "자료 분석", "탐구 설계", "적용")


class GuideConflict(APIException):
    status_code = 409
    default_detail = "내용이나 대상이 변경되었습니다. 최신 내용을 다시 확인해 주세요."


def guide_state(tenant, session, schedule):
    guide = WeeklyGuide.objects.filter(session=session).first()
    students = list(visible_students(tenant, session, schedule))
    sent = dict(
        WeeklyGuidePublication.objects.filter(dispatch__session=session, enrollment_id__in=[e.pk for e in students])
        .values("enrollment_id")
        .annotate(admitted=Max("dispatch__created_at"))
        .values_list("enrollment_id", "admitted")
    )
    records = (
        {
            s.enrollment_id: s
            for s in WeeklyGuideStudent.objects.filter(
                guide=guide,
                enrollment_id__in=[e.pk for e in students],
            )
        }
        if guide
        else {}
    )
    rows = []
    for enrollment in students:
        saved = records.get(enrollment.pk)
        rows.append(
            {
                "enrollment_id": enrollment.pk,
                "student_id": enrollment.student_id,
                "student_name": enrollment.student.name,
                "published_at": sent.get(enrollment.pk),
                "completion_percent": saved.completion_percent if saved else None,
                "dimensions": saved.dimensions if saved else {},
                "exam_feedback": saved.exam_feedback if saved else "",
                "homework_feedback": saved.homework_feedback if saved else "",
            }
        )
    return {
        "session_id": session.pk,
        "lecture_id": session.lecture_id,
        "version": guide.version if guide else 0,
        "common": {k: (guide.common if guide else {}).get(k, "") for k in COMMON_FIELDS},
        "students": rows,
        "can_manage_grants": False,  # Keep older clients from offering lecture-specific grants.
    }


def save_guide(tenant, session, schedule, data):
    # The caller locks Session, including when this is the first save.
    guide, _ = WeeklyGuide.objects.get_or_create(session=session)
    if guide.version != data["version"]:
        raise GuideConflict("다른 사용자가 안내문을 수정했습니다. 새로고침해 주세요.")
    rows = data["students"]
    ids = [r["enrollment_id"] for r in rows]
    allowed = set(visible_students(tenant, session, schedule).values_list("id", flat=True))
    if len(set(ids)) != len(ids) or not allowed.issuperset(ids):
        raise ValidationError("현재 명단의 학생만 한 번씩 선택해 주세요.")
    existing = {row.enrollment_id: row for row in WeeklyGuideStudent.objects.filter(guide=guide, enrollment_id__in=ids)}
    created, changed = [], []
    fields = ("completion_percent", "dimensions", "exam_feedback", "homework_feedback")
    for row in rows:
        original = existing.get(row["enrollment_id"])
        item = original or WeeklyGuideStudent(guide=guide, enrollment_id=row["enrollment_id"])
        dirty = False
        for key in fields:
            if key in row and getattr(item, key) != row[key]:
                setattr(item, key, row[key])
                dirty = True
        if dirty:
            (changed if original else created).append(item)
    WeeklyGuideStudent.objects.bulk_create(created)
    if changed:
        WeeklyGuideStudent.objects.bulk_update(changed, fields)
    guide.common = dict(data["common"])
    guide.version += 1
    guide.save(update_fields=["common", "version"])


def _assessment_lines(item):
    stats = item["statistics"]
    parts = []
    if item.get("status"):
        parts.append(item["status"])
    if stats:
        score = f"{stats['ranking_score']:g}점"
        if item["max_score"]:
            score += f"/{item['max_score']:g}점"
        parts.append(score)
        if stats.get("cohort_avg") is not None:
            parts.append(f"반 평균 {stats['cohort_avg']:g}점")
        comparison = ""
        if stats.get("cohort_size") is not None:
            comparison = f"{stats['cohort_size']}명" + (" 중 " if stats.get("rank") else " 응시")
        if stats.get("rank"):
            comparison += f"{stats['rank']}등"
        if stats.get("percentile") is not None:
            comparison += f" (상위 {stats['percentile']:g}%)"
        if comparison:
            parts.append(comparison)
    title = f"{item['kind']} {item['title']}"
    lines = [" · ".join([title, *parts])]
    if item["comment"]:
        lines.append(item["comment"])
    return lines


def _trend_lines(anchor, scores):
    if not anchor or not scores:
        return []
    monday = anchor - timedelta(days=anchor.weekday())
    trend, percentiles = [], []
    has_percentile = False
    for ago in range(3, -1, -1):
        week = monday - timedelta(weeks=ago)
        entries = scores.get(week, [])
        rate = "미기록"
        if entries:
            rate = f"{sum(v for _, v, _, _ in entries) * 100 / sum(m for _, _, m, _ in entries):.0f}%"
        trend.append(f"{week.month}/{week.day} {rate}")
        public = [f"{title} {pct:g}%" for title, _, _, pct in entries if pct is not None]
        if public:
            has_percentile = True
        percentiles.append(f"{week.month}/{week.day} " + (", ".join(public) if public else "—"))
    lines = ["최근 4주 시험 득점률 · " + " / ".join(trend)]
    if has_percentile:
        lines.append("최근 4주 반 내 상위 비율 · " + " / ".join(percentiles))
    return lines


def render_reports(tenant, session, state, selected):
    assessments, weekly_scores, dates, disclosures = session_assessments(tenant, session, selected)
    common = state["common"]
    labels = (("lesson", "수업"), ("exam", "시험"), ("homework", "과제"))

    def common_lines(period):
        return [f"{label} · {common[f'{period}_{field}']}" for field, label in labels if common[f"{period}_{field}"]]

    this_week, next_week = common_lines("this"), common_lines("next")
    reports = {}
    for student in state["students"]:
        eid = student["enrollment_id"]
        if eid not in selected:
            continue
        personal = [line for item in assessments[eid] for line in _assessment_lines(item)]
        if student["exam_feedback"]:
            personal.append(f"시험 피드백 · {student['exam_feedback']}")
        if student["completion_percent"] is not None:
            personal.append(f"과제 수행률 · {student['completion_percent']}%")
        if student["homework_feedback"]:
            personal.append(f"과제 피드백 · {student['homework_feedback']}")
        personal.extend(_trend_lines(dates[eid], weekly_scores.get(eid)))
        dimensions = student["dimensions"]
        if dimensions:
            personal.append(
                "영역별 성취도 · " + " / ".join(f"{key} {dimensions[key]}%" for key in DIMENSIONS if key in dimensions)
            )
        lines = []
        for heading, entries in (("이번 주", this_week), ("개인 학습 기록", personal), ("다음 주", next_week)):
            if entries:
                lines.extend([f"[{heading}]", *entries])
        reports[eid] = "\n".join(["주간 학습 안내", *lines]) if lines else ""
    return reports, disclosures
