from collections import Counter, defaultdict
from fractions import Fraction

from django.db.models import OuterRef, Subquery

from apps.domains.homework_results.models import WeeklyOmrResponse
from apps.domains.homework_results.services.weekly_omr import assignments, question_types_for


def weekly_report(tenant, anchor):
    enrollment = anchor.enrollment_id
    lecture = anchor.session.lecture
    week = anchor.homework.weeklyomrday.week
    available = assignments(tenant)
    personal = available.filter(
        enrollment_id=enrollment, session__lecture_id=lecture.pk, homework__weeklyomrday__week=week,
    ).select_related("homework__weeklyomrday").order_by("homework__weeklyomrday__day", "session__order", "pk")
    days = {row.homework_id: row.homework.weeklyomrday for row in personal}
    latest = WeeklyOmrResponse.objects.filter(
        day_id=OuterRef("homework__weeklyomrday__id"), enrollment_id=OuterRef("enrollment_id"),
    ).order_by("-attempt").values("choices")[:1]
    cohort = available.filter(homework_id__in=days).annotate(choices=Subquery(latest)).values_list(
        "homework_id", "enrollment_id", "choices",
    )
    graded_count = Counter()
    correct_sum = Counter()
    personal_answers = {}
    for homework_id, enrollment_id, choices in cohort.iterator():
        if not choices:
            continue
        key = days[homework_id].answer_key
        graded_count[homework_id] += 1
        correct_sum[homework_id] += sum(choice == answer for choice, answer in zip(choices, key))
        if enrollment_id == enrollment:
            personal_answers[homework_id] = choices

    summaries, wrong = [], []
    by_type = defaultdict(Counter)
    for homework_id, day in days.items():
        count = len(day.answer_key)
        correct = None
        if homework_id in personal_answers:
            correct = 0
            labels = question_types_for(day, day.first_number, count)
            for number, (choice, answer, label) in enumerate(
                zip(personal_answers[homework_id], day.answer_key, labels), start=day.first_number,
            ):
                label = label if label.strip() else ""
                by_type[label]["attempted"] += 1
                if choice == answer:
                    by_type[label]["correct"] += 1
                    correct += 1
                else:
                    wrong.append({"homework_id": homework_id, "day": day.day, "number": number, "question_type": label})
        graded = graded_count[homework_id]
        summaries.append({
            "homework_id": homework_id, "day": day.day, "title": day.homework.title, "count": count,
            "correct": correct, "personal_pct": round(100 * correct / count, 1) if correct is not None else None,
            "class_average_pct": round(100 * correct_sum[homework_id] / (graded * count), 1) if graded else None,
            "class_graded": graded,
        })
    rates = {
        label: Fraction(values["correct"], values["attempted"])
        for label, values in by_type.items() if label and values["correct"] < values["attempted"]
    }
    weakest = min(rates.values(), default=None)
    return {
        "enrollment_id": enrollment, "lecture": lecture.title, "lecture_id": lecture.pk, "week": week,
        "days": summaries, "wrong": wrong,
        "types": [{"question_type": label, "attempted": v["attempted"], "correct": v["correct"]} for label, v in by_type.items()],
        "weak_types": [label for label, rate in rates.items() if rate == weakest],
    }
