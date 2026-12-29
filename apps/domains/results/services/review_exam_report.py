from collections import Counter, defaultdict

from django.db.models import Exists, Max, OuterRef, Q
from django.http import Http404

from apps.core.services.jsw_academy import jsw_enabled, question_fields, school_key
from apps.domains.results.models import ResultFact, ResultItem, ReviewExamReportProfile
from apps.domains.results.services.exam_analysis_metrics import load_analysis_scores
from apps.domains.results.services.omr_subjective_completion import pending_omr_result_ids
from apps.domains.results.services.question_type_report import is_graded_mark
from apps.domains.results.utils.result_queries import latest_results_for_targets_per_enrollment
from apps.support.results.review_exam_dependencies import question_counts, report_questions, report_series, scoped_results


def require_review(request):
    tenant = getattr(request, "tenant", None)
    if not jsw_enabled(tenant):
        raise Http404


def settings_state(exam, profile=None):
    labels = profile.question_types if profile else {}
    return {"enabled": bool(profile and profile.enabled), "version": profile.version if profile else 0,
            "questions": [{"id": q["id"], "number": q["number"], "points": q["score"],
                           "label": labels.get(str(q["id"]), "")} for q in report_questions(exam)]}


def top_thirty_mean(scores, visible):
    top = (len(scores) * 3 + 9) // 10
    if not visible or top < 3 or len(scores) - top < 3:
        return None
    return round(sum(sorted(scores, reverse=True)[:top]) / top, 1)


def anonymous_leaders(scores, visible):
    """Never single out a participant by publishing a unique or two-person score."""
    if not visible or len(scores) < 6:
        return []
    frequency = Counter(scores)
    top = sorted(scores, reverse=True)[:3]
    return top if all(frequency[value] >= 3 for value in top) else []


def thresholds(scores, visible):
    """The score required to reach each upper fraction, with at least three on either side."""
    ordered = sorted(scores, reverse=True) if visible else []
    n = len(ordered)
    result = {}
    for percentage in (10, 20, 30, 50):
        count = (n * percentage + 99) // 100
        result[str(percentage)] = ordered[count - 1] if 3 <= count <= n - 3 else None
    return result


def source_summaries(questions):
    by_source = defaultdict(Counter)
    for question in questions:
        if not question["source"] or question["correct"] is None:
            continue
        values = by_source[question["source"]]
        values["attempted"] += 1
        values["correct"] += int(question["correct"])
        rate = question["class"]["rate"]
        if rate is None:
            values["hidden"] = 1
        else:
            values["miss_rates"] += rate
    return [
        {"question_type": source, "attempted": values["attempted"], "correct": values["correct"],
         "personal_pct": percent(values["correct"], values["attempted"]),
         "class_wrong_pct": None if values["hidden"] else round(values["miss_rates"] / values["attempted"], 1)}
        for source, values in by_source.items()
    ]


def percent(n, d):
    return round(100 * n / d, 1) if d else None


def benchmark(rates, *, visible, show_count):
    # Never derive another individual's score from a two-person benchmark.
    available = visible and len(rates) >= 3
    return {"count": len(rates) if available and show_count else None,
            "rate": round(sum(rates) / len(rates), 1) if available else None}


def initial_item_rows(*, tenant, rows, scores, structure):
    snapshots, attempts = {}, {}
    for result in rows:
        key = (result.target_id, result.enrollment_id)
        if key not in scores:
            continue
        attempt_id = scores[key].initial.attempt_id
        if result.attempt_id == attempt_id:
            snapshots[result.pk] = key
        elif attempt_id:
            attempts[attempt_id] = key
    items = defaultdict(dict)
    for row_id, question, owner, correct, source in ResultItem.objects.filter(
        result_id__in=snapshots, question__sheet__exam__tenant=tenant
    ).values_list("result_id", "question_id", "question__sheet__exam_id", "is_correct", "source").iterator():
        key = snapshots[row_id]
        if owner == structure[key[0]] and is_graded_mark(source):
            items[key][question] = correct
    if attempts:
        from apps.support.results.review_exam_dependencies import valid_question_structures
        # Select before checking the source. A pending correction supersedes any older mark.
        latest = ResultFact.objects.current().filter(
            target_type="exam", target_id__in=structure, attempt_id__in=attempts, enrollment__tenant=tenant,
        ).exclude(question_id=0).order_by().values(
            "target_id", "enrollment_id", "attempt_id", "question_id",
        ).annotate(last_id=Max("id")).values("last_id")
        facts = ResultFact.objects.filter(pk__in=latest).order_by().values_list(
            "target_id", "enrollment_id", "attempt_id", "question_id", "is_correct", "source", "meta__status",
        )
        owners = valid_question_structures(tenant, {row[3] for row in facts})
        for eid, enrollment_id, attempt, question, correct, source, status in facts:
            key = (eid, enrollment_id)
            if key == attempts[attempt] and owners.get(question) == structure[eid] and is_graded_mark(source, status):
                items[key][question] = correct
    return items


def report(tenant, exam, target, *, student_view):
    if not ReviewExamReportProfile.objects.filter(exam=exam, enabled=True).exists():
        return {"status": "unconfigured"}
    rounds = report_series(tenant, target, exam, student_view=student_view)
    if not rounds:
        return {"status": "ambiguous_session"}
    by_exam = {r["id"]: r for r in rounds}
    structure = {eid: eid if r["sheet__id"] else r["template_exam_id"] or eid for eid, r in by_exam.items()}
    qs = latest_results_for_targets_per_enrollment(target_type="exam", target_ids=by_exam)
    rows = list(scoped_results(qs, tenant, target.lecture, include_attendance=not student_view).filter(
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
    items = initial_item_rows(tenant=tenant, rows=rows, scores=confirmed, structure=structure)
    own_items = items.get(own, {})
    rates, school_rates, raw_scores = defaultdict(list), defaultdict(list), defaultdict(list)
    score_totals = defaultdict(list)
    for (eid, enrollment_id), score in confirmed.items():
        rate = score.initial.total_score * 100 / score.initial.max_score
        rates[eid].append(rate)
        raw_scores[eid].append(score.initial.total_score)
        score_totals[enrollment_id].append(score.initial.total_score)
        if enrollment_id in school_members:
            school_rates[eid].append(rate)
    counts_by_structure = question_counts(tenant, structure.values())
    trends = []
    completion = {}
    for r in rounds:
        eid = r["id"]
        mine = confirmed.get((eid, target.pk))
        number = r["sessions__order"]
        completion[number] = completion.get(number, False) or mine is not None
        if not mine:
            continue
        allow = not student_view or r["student_rank_published"]
        counts = not student_view or r["student_cohort_size_published"]
        number = counts_by_structure.get(structure[eid], 0)
        marks = items.get((eid, target.pk), {})
        trends.append({"date": r["sessions__date"], "question_count": number,
                       "correct": sum(marks.values()) if number and len(marks) == number else None,
                       "top30": top_thirty_mean(raw_scores[eid], allow),
                       "exam_id": eid, "title": r["title"], "round": r["sessions__order"],
                       "score": mine.initial.total_score, "max_score": mine.initial.max_score,
                       "rate": percent(mine.initial.total_score, mine.initial.max_score),
                       "class": benchmark(rates[eid], visible=allow, show_count=counts),
                       "school": benchmark(school_rates[eid], visible=allow and len(rates[eid]) - len(school_rates[eid]) != 1,
                                           show_count=counts)})
    # Per-question denominators include graded items only. Total-only scores never create invented marks.
    all_misses, school_misses = defaultdict(list), defaultdict(list)
    current_types, accumulated = defaultdict(list), defaultdict(list)
    # Suppress a whole type if a single contributing exam has a private or tiny sample.
    type_totals = defaultdict(Counter)
    type_members = defaultdict(set)
    hidden_types = set()
    for (eid, enrollment_id), marks in items.items():
        labels = by_exam[eid]["review_report_profile__question_types"]
        for qid, correct in marks.items():
            if eid == exam.pk:
                all_misses[qid].append(0 if correct else 100)
                if enrollment_id in school_members:
                    school_misses[qid].append(0 if correct else 100)
            label, _ = question_fields(labels.get(str(qid), ""))
            if student_view and not by_exam[eid]["student_rank_published"]:
                hidden_types.add(label)
            type_members[eid, label].add(enrollment_id)
            type_totals[label]["count"] += 1
            type_totals[label]["wrong"] += int(not correct)
            if enrollment_id == target.pk:
                accumulated[label].append(correct)
                if eid == exam.pk:
                    current_types[label].append(correct)
    labels = by_exam[exam.pk]["review_report_profile__question_types"]
    visible = not student_view or exam.student_rank_published
    count_visible = not student_view or exam.student_cohort_size_published
    questions = [{"number": q["number"], "points": q["score"], "label": label, "source": source,
                  "correct": own_items.get(q["id"]),
                  "class": benchmark(all_misses[q["id"]], visible=visible, show_count=count_visible),
                  "school": benchmark(school_misses[q["id"]], visible=visible and len(all_misses[q["id"]]) - len(school_misses[q["id"]]) != 1,
                                      show_count=count_visible)}
                 for q in report_questions(exam) for label, source in [question_fields(labels.get(str(q["id"]), ""))]]
    types = []
    hidden_types.update(label for (_, label), members in type_members.items() if len(members) < 3)
    for label, solved in sorted(accumulated.items()):
        here = current_types[label]
        totals = type_totals[label]
        types.append({"label": label, "correct": sum(here), "attempted": len(here),
                      "class_wrong_pct": None if label in hidden_types else percent(totals["wrong"], totals["count"]),
                      "cumulative_correct": sum(solved), "cumulative_attempted": len(solved)})
    allow_series = not student_view or all(r["student_rank_published"] for r in rounds)
    complete = [round(sum(scores), 2) for scores in score_totals.values() if len(scores) == len(rounds)]
    return {"status": "ready", "student_name": target.student.name, "lecture": target.lecture.title,
            "rounds": [{"number": n, "complete": value} for n, value in completion.items()],
            "sources": source_summaries(questions), "percentiles": thresholds(raw_scores[exam.pk], visible),
            "leaders": anonymous_leaders(raw_scores[exam.pk], visible),
            "cumulative_leaders": anonymous_leaders(complete, allow_series),
            "date": by_exam[exam.pk]["sessions__date"], "grade": target.student.grade,
            "school": school[1] if school else "", "exam": exam.title, "trends": trends, "types": types, "questions": questions}
