"""Derive review candidates only from agreeing native question/teacher layouts."""
import re

from academy.domain.tools.segmentation_review import review_number, workbook_ref
from academy.domain.tools.workbook_answers import parse_workbook_key


def _grammar(prompt, rows):
    if rows.count("주제 완성") != 1 or "주제 완성" not in prompt:
        return None
    at = rows.index("주제 완성")
    topics = rows[at + 1:at + 4]
    if (len(rows) < at + 5 or not rows[at + 4].startswith("근거:")
            or re.findall("[ⓐⓑⓒ]", prompt) != list("ⓐⓑⓒ")):
        return None
    words = []
    options = re.findall(r"\[([^\[\]]+)\]\s*(\d+)\)", prompt)
    choices = [row for row in rows[:at] if re.match(r"^\d+\)", row)]
    if len(choices) != 9 or len(options) != 9:
        return None
    for i, ((pair, printed), choice) in enumerate(zip(options, choices), 1):
        label, _, word = choice.partition(" ")
        offered = [" ".join(value.split()) for value in pair.split("/")]
        if (printed != str(i) or label != f"{i})" or len(offered) != 2 or not all(offered)
                or offered.count(word) != 1):
            return None
        words.append(word)
    for symbol, row in zip("ⓐⓑⓒ", topics):
        match = re.fullmatch(symbol + r"\s*([^()|/]+?)(?:\s*\(([^()|/]+?)도\s*정답\))?", row)
        if not match:
            return None
        words.append("|".join(value for value in match.groups() if value))
    return "[어법·주제] " + " / ".join(words)


def _blanks(prompt, rows):
    initials = re.findall(r"(?m)(?<!\S)([A-Za-z])[ \t]*$", prompt)
    words = []
    for row in rows:
        if re.fullmatch(r"빈칸 채우기 \d+지문 · 문장 삽입 \d+지문", row):
            continue
        match = re.fullmatch(r"(\d+)\) ([a-zA-Z-]+) .*[가-힣].*", row)
        if not match or int(match[1]) != len(words) + 1:
            return None
        words.append(match[2])
    if [word[0] for word in words] != initials:
        return None
    return "[빈칸] " + " / ".join(words)


def recognize_workbook_key(prompt, explanation, printed):
    """Printed unit and number must agree even after day/section matching."""
    rows = explanation.strip().splitlines()
    head = prompt.splitlines()
    if (len(head) < 3 or len(rows) < 3 or len(explanation) >= 2000
            or not re.fullmatch(r"\d{1,3}", rows[0]) or int(rows[0]) != printed
            or head[0] != rows[0] or not re.fullmatch(r"\d+(강|번)", rows[1])
            or head[1].split()[-1:] != [rows[1]]):
        return None
    if re.fullmatch("[BCD]-[BCD]-[BCD]", rows[2]):
        if (re.findall(r"\(([A-D])\)", prompt) != list("ABCD")
                or not re.search(r"_{2,}\s*→\s*_{2,}\s*→\s*_{2,}\s*$", prompt)
                or any(re.fullmatch("[BCD]-[BCD]-[BCD]", line) for line in rows[3:])):
            return None
        key = "[순서] " + rows[2]
    elif "주제 완성" in rows:
        key = _grammar(prompt, rows[2:])
    else:
        key = _blanks(prompt, rows[2:])
    return key if parse_workbook_key(key) else None


def workbook_candidates(questions, prompts, matched, teacher_keys):
    occupied = {workbook_ref(row) for row in teacher_keys}
    for question in questions:
        ref = workbook_ref(question)
        number = review_number(question)
        row = matched.get(number)
        if (not ref or ref in occupied or not row or workbook_ref(row) != ref
                or row.get("source_render_mode") != "source_region_preserved"
                or not row.get("source_attachment_image_key") or question.get("quality_flags")):
            continue
        answer = recognize_workbook_key(prompts.get(number, ""), row.get("text", ""), ref[2])
        if answer:
            yield {
                "question_number": number, "workbook_ref": list(ref), "page_index": row["page_index"],
                "source": "source_file", "match_confidence": 1.0, "answer": answer,
                "source_image_key": row["source_attachment_image_key"], "source_text": row["text"][:500],
            }
