from collections import Counter, defaultdict

from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.http import Http404

from apps.api.config.settings import jeongseongwon_review_env as review
from apps.domains.results.models import ResultFact, ResultItem, ReviewExamReportProfile
from apps.domains.results.services.exam_analysis_metrics import load_analysis_scores
from apps.domains.results.services.omr_subjective_completion import pending_omr_result_ids
from apps.domains.results.utils.result_queries import latest_results_for_targets_per_enrollment
from apps.support.results.review_exam_dependencies import report_questions, report_series, scoped_results


def require_review(request):
    tenant = getattr(request, "tenant", None)
    if (not getattr(settings, "JSW_REVIEW_EXAM_REPORT_ENABLED", False)
            or request.get_host().lower().removesuffix(":443") != review.HOST
            or getattr(tenant, "pk", None) != review.TENANT_ID or tenant.code != review.TENANT_CODE):
        raise Http404


def settings_state(exam, profile=None):
    labels = profile.question_types if profile else {}
    return {"enabled": bool(profile and profile.enabled), "version": profile.version if profile else 0,
            "questions": [{"id": q["id"], "number": q["number"], "points": q["score"],
                           "label": labels.get(str(q["id"]), "")} for q in report_questions(exam)]}


def school_key(student):
    field = {"HIGH": "high_school", "MIDDLE": "middle_school", "ELEMENTARY": "elementary_school"}.get(student.school_type)
    value = (getattr(student, field, "") or "").strip() if field else ""
    return (student.school_type, value) if value else None


def percent(n, d):
    return round(100 * n / d, 1) if d else None


def benchmark(rates, *, visible, show_count):
    # Never derive another individual's score from a two-person benchmark.
    available = visible and len(rates) >= 3
    return {"count": len(rates) if available and show_count else None,
            "rate": round(sum(rates) / len(rates), 1) if available else None}


def initial_item_rows(*, tenant, exam, target, rows, scores, structure):
    snapshots, attempts = {}, {}
    for result in rows:
        key = (result.target_id, result.enrollment_id)
        if key not in scores or (result.target_id != exam.id and result.enrollment_id != target.id):
            continue
        attempt_id = scores[key].initial.attempt_id
        if result.attempt_id == attempt_id:
            snapshots[result.pk] = key
        elif attempt_id:
            attempts[attempt_id] = key
    items = defaultdict(dict)
    for row_id, question, owner, correct in ResultItem.objects.filter(
        result_id__in=snapshots, question__sheet__exam__tenant=tenant
    ).exclude(source="online_pending").values_list("result_id", "question_id", "question__sheet__exam_id", "is_correct"):
        key = snapshots[row_id]
        if owner == structure[key[0]]:
            items[key][question] = correct
    if attempts:
        from apps.support.results.review_exam_dependencies import valid_question_structures
        facts = list(ResultFact.objects.current().filter(target_type="exam", attempt_id__in=attempts,
                         enrollment__tenant=tenant).order_by("-id")
                     .values_list("target_id", "enrollment_id", "attempt_id", "question_id", "is_correct"))
        owners = valid_question_structures(tenant, {row[3] for row in facts})
        for eid, enrollment_id, attempt, question, correct in facts:
            key = (eid, enrollment_id)
            if key == attempts[attempt] and owners.get(question) == structure[eid]:
                items[key].setdefault(question, correct)
    return items


def report(tenant, exam, target, *, student_view):
    if not ReviewExamReportProfile.objects.filter(exam=exam, enabled=True).exists():
        return {"status": "unconfigured"}
    rounds = report_series(tenant, target.lecture, exam, student_view=student_view)
    if not rounds:
        return {"status": "ambiguous_session"}
    by_exam = {r["id"]: r for r in rounds}
    structure = {eid: eid if r["sheet__id"] else r["template_exam_id"] or eid for eid, r in by_exam.items()}
    qs = latest_results_for_targets_per_enrollment(target_type="exam", target_ids=by_exam)
    rows = list(scoped_results(qs, tenant, target.lecture).filter(
        Q(submitted_at__isnull=False) | Q(attempt__status="done") | Exists(ResultItem.objects.filter(result_id=OuterRef("pk")))
    ))
    pending = pending_omr_result_ids(rows)
    rows = [r for r in rows if r.pk not in pending and (r.attempt_id is None or
            (r.attempt.exam_id == r.target_id and r.attempt.enrollment_id == r.enrollment_id))]
    all_scores = load_analysis_scores(results=rows, exam_maxima={eid: r["max_score"] for eid, r in by_exam.items()}, tenant=tenant)
    unique = Counter((r.target_id, r.enrollment.student_id) for r in rows)
    confirmed = {(r.target_id, r.enrollment_id): all_scores[(r.target_id, r.enrollment_id)] for r in rows
                 if unique[(r.target_id, r.enrollment.student_id)] == 1
                 and all_scores[(r.target_id, r.enrollment_id)].status == "DONE"
                 and (all_scores[(r.target_id, r.enrollment_id)].initial.max_score or 0) > 0}
    own = (exam.pk, target.pk)
    if own not in confirmed:
        return {"status": "ungraded"}
    school = school_key(target.student)
    school_members = {r.enrollment_id for r in rows if school and school_key(r.enrollment.student) == school}
    items = initial_item_rows(tenant=tenant, exam=exam, target=target, rows=rows, scores=confirmed, structure=structure)
    own_items = items.get(own, {})
    rates, school_rates = defaultdict(list), defaultdict(list)
    for (eid, enrollment_id), score in confirmed.items():
        rate = score.initial.total_score * 100 / score.initial.max_score
        rates[eid].append(rate)
        if enrollment_id in school_members:
            school_rates[eid].append(rate)
    trends = []
    for r in rounds:
        eid = r["id"]
        mine = confirmed.get((eid, target.pk))
        if not mine:
            continue
        allow = not student_view or r["student_rank_published"]
        counts = not student_view or r["student_cohort_size_published"]
        trends.append({"exam_id": eid, "title": r["title"], "round": r["sessions__order"],
                       "score": mine.initial.total_score, "max_score": mine.initial.max_score,
                       "rate": percent(mine.initial.total_score, mine.initial.max_score),
                       "class": benchmark(rates[eid], visible=allow, show_count=counts),
                       "school": benchmark(school_rates[eid], visible=allow and len(rates[eid]) - len(school_rates[eid]) != 1,
                                           show_count=counts)})
    # Per-question denominators include graded items only. Total-only scores never create invented marks.
    all_misses, school_misses = defaultdict(list), defaultdict(list)
    current_types, accumulated = defaultdict(list), defaultdict(list)
    for (eid, enrollment_id), marks in items.items():
        labels = by_exam[eid]["review_report_profile__question_types"]
        for qid, correct in marks.items():
            if eid == exam.pk:
                all_misses[qid].append(0 if correct else 100)
                if enrollment_id in school_members:
                    school_misses[qid].append(0 if correct else 100)
            if enrollment_id == target.pk:
                label = labels.get(str(qid), "")
                accumulated[label].append(correct)
                if eid == exam.pk:
                    current_types[label].append(correct)
    labels = by_exam[exam.pk]["review_report_profile__question_types"]
    visible = not student_view or exam.student_rank_published
    count_visible = not student_view or exam.student_cohort_size_published
    questions = [{"number": q["number"], "points": q["score"], "label": labels.get(str(q["id"]), ""),
                  "correct": own_items.get(q["id"]),
                  "class": benchmark(all_misses[q["id"]], visible=visible, show_count=count_visible),
                  "school": benchmark(school_misses[q["id"]], visible=visible and len(all_misses[q["id"]]) - len(school_misses[q["id"]]) != 1,
                                      show_count=count_visible)}
                 for q in report_questions(exam)]
    types = []
    for label, solved in sorted(accumulated.items()):
        here = current_types[label]
        types.append({"label": label, "correct": sum(here), "attempted": len(here),
                      "cumulative_correct": sum(solved), "cumulative_attempted": len(solved)})
    return {"status": "ready", "student_name": target.student.name, "lecture": target.lecture.title,
            "school": school[1] if school else "", "exam": exam.title, "trends": trends, "types": types, "questions": questions}
