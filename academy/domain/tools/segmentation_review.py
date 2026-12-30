"""Small, deterministic checks shared by exam review and Matchup."""

from collections import Counter

NUMBER_WARNINGS = (
    "ambiguous_question_numbers",
    "unmatched_answer_numbers",
    "unmatched_teacher_explanation_numbers",
    "missing_question_numbers",
)
CROP_WARNINGS = frozenset({
    "question_overlap", "figure_clipped", "choices_clipped", "image_missing",
    "continued_choices", "continuation_uncertain", "number_unverified",
})


def page_numbering_restarts(sequences):
    """Apply the same test before filtering PDF regions and numbering Matchup boxes."""
    rows = [row for row in sequences if row]
    pages = [{n for n in row if type(n) is int and n > 0} for row in rows]
    if len(pages) < 5 and any(len(page) != len(row) for page, row in zip(pages, rows)):
        # A partial scan is not proof of a second numbered section.
        return False
    pages = [row for row in pages if row]
    # Two short sections can span multiple pages each (1,2 / 3,4 / 1,2 / 3,4).
    # Require a second contiguous prefix and a continuation. A final row of
    # low diagram labels next to a high question number is not sufficient.
    seen = set()
    for i, row in enumerate(pages[:-1]):
        # Longer exams use the splitter's section-aware deduplication, which
        # can reject low diagram labels at the end of the second section.
        if (1 in seen and 2 in seen and max(seen) < 8 and min(row) == 1 and max(row) == len(row)
                and len(pages[i + 1]) >= 2
                and pages[i + 1] == set(range(len(row) + 1, len(row) + 1 + len(pages[i + 1])))):
            return True
        seen.update(row)
    if len(pages) < 5:
        # A single duplicate at a page break (1,2 then 2,3) is not a restart.
        return len(pages) >= 2 and all(min(row) == 1 and max(row) == len(row) for row in pages)
    low = sum(bool(row & {1, 2, 3}) for row in pages)
    repeated = Counter(n for row in pages for n in row)
    repeats = sum(count >= 2 for count in repeated.values())
    return low >= max(5, int(len(pages) * .4)) or (repeats >= 5 and repeats / len(repeated) >= .3)


def internal_number_gaps(numbers):
    """Only infer short gaps between printed numbers. Never guess a start or an end."""
    ordered = sorted({n for n in numbers if type(n) is int and 1 <= n <= 999})
    gaps = []
    for left, right in zip(ordered, ordered[1:]):
        # Written response sections use synthetic offsets (101, 201, ...).
        if 1 < right - left <= 11 and not (right > 100 and right % 100 == 1):
            gaps.extend(range(left + 1, right))
    return gaps


def workbook_ref(row):
    ref = row.get("workbook_ref")
    if isinstance(ref, (list, tuple)) and len(ref) == 3 and all(type(v) is int and v > 0 for v in ref):
        return tuple(ref)
    return None


def review_number(question):
    # The printed local number alone cannot identify a multi-day item.
    if workbook_ref(question):
        return int(question["number"])
    return int(question.get("original_number") or question.get("number") or 0)


def _workbook_matches(questions, entries):
    refs = {workbook_ref(q): review_number(q) for q in questions}
    numbers = set(refs.values())
    if None in refs or len(refs) != len(questions) or len(numbers) != len(questions) or any(
        workbook_ref(q)[2] != q.get("original_number") for q in questions
    ):
        return {}, numbers, set()
    # Only one printed series can be paired with an unscoped source.
    single = len({ref[:2] for ref in refs}) == 1
    by_local = {ref[2]: number for ref, number in refs.items()}
    ambiguous = {review_number(q) for q in questions if "number_unverified" in (q.get("quality_flags") or [])}
    extras = set()
    matched = {}
    for entry in entries:
        ref = workbook_ref(entry)
        local = int(entry.get("question_number") or 0)
        number = refs.get(ref)
        if "workbook_ref" not in entry:
            if not single:
                ambiguous.update(n for key, n in refs.items() if key[2] == local)
            else:
                number = by_local.get(local)
        if not number:
            extras.add(ref[2] if ref else local)
        elif number in matched or (ref and local not in (number, ref[2])):
            ambiguous.add(number)
        else:
            matched[number] = {**entry, "question_number": number}
    return {n: row for n, row in matched.items() if n not in ambiguous}, ambiguous, extras


def match_numbered_source(
    questions: list[dict], entries: list[dict],
) -> tuple[dict[int, dict], set[int], set[int]]:
    """Return unique matches, ambiguous numbers and source-only numbers.

    Use the printed number, not a replacement assigned to keep crop IDs unique.
    Run separately for answers and explanations so a conflict in one source
    cannot displace a trusted fact from the other.
    """
    if any("workbook_ref" in q for q in questions):
        return _workbook_matches(questions, entries)
    if len({ref[:2] for row in entries if (ref := workbook_ref(row))}) > 1:
        return {}, {review_number(q) for q in questions}, set()
    printed = Counter(review_number(q) for q in questions)
    counts = Counter(int(row.get("question_number") or 0) for row in entries)
    ambiguous = {n for n in printed if n > 0 and (printed[n] > 1 or counts[n] > 1)}
    for q in questions:
        if "number_unverified" in (q.get("quality_flags") or []):
            tentative = int(q.get("original_number") or q.get("number") or 0)
            if tentative > 0 and counts[tentative]:
                ambiguous.add(tentative)
    matches = {
        n: row for row in entries
        if (n := int(row.get("question_number") or 0)) > 0
        and n in printed and n not in ambiguous
    }
    extras = {n for n in counts if n > 0 and n not in printed}
    return matches, ambiguous, extras
