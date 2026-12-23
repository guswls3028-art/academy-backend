"""Give the authenticated exam taker objective bubble positions only. No scan or identity data."""


def add_photo_choices(questions):
    from apps.domains.assets.omr.services.meta_generator import build_objective_template_meta

    choices = [q for q in questions if q.get("question_kind") == "choice"]
    numbers = [q["number"] for q in choices]
    if not numbers or len(set(numbers)) != len(numbers) or any(n <= 0 for n in numbers):
        return
    meta = build_objective_template_meta(
        question_count=len(numbers), n_choices=5, choice_question_numbers=numbers,
    )
    if (
        meta.get("version") != "v15" or not meta.get("layout", {}).get("safe")
        or meta.get("page") != {"width": 297, "height": 210}
    ):
        return
    boxes = {}
    for row in meta["questions"]:
        cells = row.get("choices", [])
        if [str(cell["label"]) for cell in cells] != ["1", "2", "3", "4", "5"]:
            return
        boxes[row["question_number"]] = [
            {"x": cell["center"]["x"], "y": cell["center"]["y"]} for cell in cells
        ]
    if set(boxes) != set(numbers):
        return
    for question in choices:
        question["photo_choices"] = boxes[question["number"]]
