from collections import Counter, defaultdict
from fractions import Fraction

from django.db.models import OuterRef, Subquery

from apps.core.services.jsw_academy import question_fields, school_key
from apps.domains.homework_results.models import WeeklyOmrComment, WeeklyOmrResponse
from apps.domains.homework_results.services.weekly_omr import assignments, question_types_for


def latest_comment(tenant, anchor):
    return WeeklyOmrComment.objects.filter(
        session_id=anchor.session_id, enrollment_id=anchor.enrollment_id,
        session__lecture__tenant=tenant, enrollment__tenant=tenant,
    ).order_by("-version").first()


def type_summaries(totals):
    return [
        {"question_type": label, "attempted": v["attempted"], "correct": v["correct"],
         "personal_pct": round(100 * v["correct"] / v["attempted"], 1),
         "class_wrong_pct": round(100 * v["missed"] / v["samples"], 1) if v["samples"] and not v["hidden"] else None}
        for label, v in totals.items()
    ]


def weekly_report(tenant, anchor, *, staff):
    enrollment = anchor.enrollment_id
    student = anchor.enrollment.student
    school = school_key(student)
    lecture = anchor.session.lecture
    week = anchor.homework.weeklyomrday.week
    available = assignments(tenant)
    personal = available.filter(
        enrollment_id=enrollment, session__lecture_id=lecture.pk, homework__weeklyomrday__week__lte=week,
    ).select_related("homework__weeklyomrday").order_by("homework__weeklyomrday__week", "homework__weeklyomrday__day", "session__order", "pk")
    days = {row.homework_id: row.homework.weeklyomrday for row in personal}
    latest = WeeklyOmrResponse.objects.filter(
        day_id=OuterRef("homework__weeklyomrday__id"), enrollment_id=OuterRef("enrollment_id"),
    ).order_by("-attempt").values("choices")[:1]
    cohort = available.filter(homework_id__in=days).annotate(choices=Subquery(latest)).values_list(
        "homework_id", "enrollment_id", "choices",
    )
    completion = {day.week: False for day in days.values()}
    graded_count = Counter()
    # Each Day has a fixed printed order. Sum these same counts for the Day average.
    question_hits = {pk: [0] * len(day.answer_key) for pk, day in days.items()}
    personal_answers = {}
    for homework_id, enrollment_id, choices in cohort.iterator():
        if enrollment_id == enrollment and choices is not None:
            completion[days[homework_id].week] = True
        if not choices:
            continue
        key = days[homework_id].answer_key
        graded_count[homework_id] += 1
        hits_by_number = question_hits[homework_id]
        for offset, (choice, answer) in enumerate(zip(choices, key)):
            if choice == answer:
                hits_by_number[offset] += 1
        if enrollment_id == enrollment:
            personal_answers[homework_id] = choices

    summaries, wrong, questions = [], [], []
    by_type = defaultdict(Counter)
    cumulative = defaultdict(Counter)
    sources = defaultdict(Counter)
    cumulative_sources = defaultdict(Counter)
    for homework_id, day in days.items():
        count = len(day.answer_key)
        correct = None
        graded = graded_count[homework_id]
        # A two-person average discloses the other student's score to a participant.
        compare = graded > 0 and (staff or graded >= 3)
        if homework_id in personal_answers:
            correct = 0
            labels = question_types_for(day, day.first_number, count)
            for number, (choice, answer, label) in enumerate(
                zip(personal_answers[homework_id], day.answer_key, labels), start=day.first_number,
            ):
                label, source = question_fields(label if label.strip() else "")
                hits = question_hits[homework_id][number - day.first_number]
                counts = Counter(attempted=1, correct=int(choice == answer), missed=graded - hits,
                                 samples=graded, hidden=int(not compare))
                cumulative[label].update(counts)
                if source:
                    cumulative_sources[source].update(counts)
                if day.week != week:
                    continue
                by_type[label].update(counts)
                if source:
                    sources[source].update(counts)
                item = {"homework_id": homework_id, "day": day.day, "number": number, "question_type": label,
                        "source": source}
                questions.append({**item, "correct": choice == answer,
                                  "class_correct_pct": round(100 * hits / graded, 1) if compare else None})
                if choice == answer:
                    correct += 1
                else:
                    wrong.append(item)
        if day.week != week:
            continue
        summaries.append({
            "achieved": correct * 100 >= day.threshold * count if correct is not None else None,
            "homework_id": homework_id, "day": day.day, "title": day.homework.title, "count": count,
            "correct": correct, "personal_pct": round(100 * correct / count, 1) if correct is not None else None,
            "class_average_pct": round(100 * sum(question_hits[homework_id]) / (graded * count), 1) if compare else None,
            "class_graded": graded,
        })
    rates = {
        label: Fraction(values["correct"], values["attempted"])
        for label, values in by_type.items() if label and values["correct"] < values["attempted"]
    }
    weakest = min(rates.values(), default=None)
    revision = latest_comment(tenant, anchor)
    return {
        "rounds": [{"number": n, "complete": value} for n, value in completion.items()],
        "session_id": anchor.session_id, "comment": revision.comment if revision else "",
        "comment_version": revision.version if revision else 0, "questions": questions,
        "enrollment_id": enrollment, "lecture": lecture.title, "lecture_id": lecture.pk, "week": week,
        "days": summaries, "wrong": wrong,
        "types": type_summaries(by_type), "cumulative_types": type_summaries(cumulative),
        "sources": type_summaries(sources), "cumulative_sources": type_summaries(cumulative_sources),
        "student_name": student.name, "school": school[1] if school else "", "grade": student.grade,
        "date": anchor.session.date,
        "weak_types": [label for label, rate in rates.items() if rate == weakest],
    }
