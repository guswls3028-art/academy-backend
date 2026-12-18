"""Isolated worker image check. No DB, provider credentials or customer data."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.problem_studio_pdf_prototype import build_output_pdf


def verify_problem_studio_pdf() -> None:
    import fitz

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "workbook.pdf"
        output = root / "review.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 72), "1. Solve 2x = 6.")
            pdf.save(str(source))
        item = {
            "input_sha256": "a" * 64,
            "answer": "x = 3",
            "explanation": "양변을 같은 수로 나눕니다.",
            "answer_check": "대입하면 등식이 성립합니다.",
        }
        (root / "solutions.json").write_text(
            json.dumps({"items": {"1": item}}), encoding="utf-8",
        )
        report = build_output_pdf(
            source=source,
            output=output,
            work_dir=root,
            manifest={
                "source": {"page_count": 1},
                "items": [{"number": 1, "input_sha256": item["input_sha256"]}],
            },
            allow_incomplete=False,
        )
        with fitz.open(str(output)) as pdf:
            if pdf.page_count != 2 or "2x = 6" not in pdf[0].get_text():
                raise RuntimeError("Problem Studio source preservation failed")
            appendix = pdf[1].get_text()
            if report["solution_count"] != 1 or "통합과학" in appendix or not all(
                text in appendix for text in ("정답", "검수", item["explanation"], item["answer_check"])
            ):
                raise RuntimeError("Problem Studio Korean appendix verification failed")


if __name__ == "__main__":
    verify_problem_studio_pdf()
