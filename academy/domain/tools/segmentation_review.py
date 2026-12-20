"""Small, deterministic checks shared by exam review and Matchup."""

NUMBER_WARNINGS = (
    "unmatched_answer_numbers",
    "unmatched_teacher_explanation_numbers",
    "missing_question_numbers",
)
CROP_WARNINGS = frozenset({"question_overlap", "figure_clipped", "choices_clipped", "image_missing"})


def internal_number_gaps(numbers):
    """Only infer short gaps between printed numbers. Never guess a start or an end."""
    ordered = sorted({n for n in numbers if type(n) is int and 1 <= n <= 999})
    gaps = []
    for left, right in zip(ordered, ordered[1:]):
        # Written response sections use synthetic offsets (101, 201, ...).
        if 1 < right - left <= 11 and not (right > 100 and right % 100 == 1):
            gaps.extend(range(left + 1, right))
    return gaps
