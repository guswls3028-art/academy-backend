"""Document-local evidence for repeated text in approved exam PDF crops."""

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import re

from apps.domains.exams.models import ExamQuestion


def _material(item):
    return (
        item.get("enrollment_id"), item.get("source_type", "exam"),
        item.get("source_id") or item.get("exam_id"), item.get("exam_id"),
    )


@dataclass
class Passage:
    width: int
    height: int
    # A document may contain several questions with the same heading but different
    # pixels. Keep each first successful rendering, never a previous student's.
    references: dict = field(default_factory=dict)

    def prepare(self, image, data, entry):
        from PIL import Image

        top, original_digest, position = entry
        bottom = top + self.height
        if (top < 0 or bottom >= image.height or self.width > image.width
                or sha256(data).hexdigest() != original_digest):
            return image, None, None
        with image.crop((0, top, self.width, bottom)) as fragment:
            digest = sha256(fragment.tobytes()).digest()
        first = self.references.get(digest)
        if first is None:
            # Commit the reference only after decoding and thumbnail generation succeed.
            return image, None, (digest, position)
        if first[1] == position[1]:
            return image, None, None
        if self.width < image.width:
            # Stacked tiles can have different widths. Never lose anything to the right.
            with image.crop((self.width, top, image.width, bottom)) as side:
                if any(low != 255 for low, _ in side.getextrema()):
                    return image, None, None
        # Only remove the exact repeated rectangle. Keep everything above it, the
        # full question, any stacked continuation choices and any writing space.
        result = Image.new("RGB", (image.width, image.height - self.height), "white")
        if top:
            with image.crop((0, 0, image.width, top)) as before:
                result.paste(before, (0, 0))
        with image.crop((0, bottom, image.width, image.height)) as after:
            result.paste(after, (0, top))
        image.close()
        return result, first, None


def attach_passages(rows, *, tenant_id):
    """Only trust approved, unchanged content-addressed crops, within a single sheet and material."""
    counts = Counter(_material(item) for item in rows)
    prefix = f"tenants/{tenant_id}/exams/questions/"
    candidates = [
        (index, item) for index, item in enumerate(rows, 1)
        if item.get("question_id") and item.get("exam_id")
        and counts[_material(item)] > 1 and str(item.get("_question_image_key") or "").startswith(prefix)
    ]
    if not candidates:
        return
    questions = {
        row["pk"]: row for row in ExamQuestion.objects.filter(
            sheet__exam__tenant_id=tenant_id, pk__in=[item["question_id"] for _, item in candidates],
        ).values("pk", "sheet_id", "sheet__exam_id", "number", "image_key", "region_meta")
    }
    groups = {}
    for index, item in candidates:
        row = questions.get(item["question_id"])
        if not row or row["number"] != item.get("question_number") or row["image_key"] != item["_question_image_key"]:
            continue
        meta = row["region_meta"]
        mark = meta.get("shared_passage_v1") if isinstance(meta, dict) else None
        if (not isinstance(mark, dict) or meta.get("problem_crop_ratio") != 1.0
                or meta.get("detected_number") != row["number"] or mark.get("number") != row["number"]):
            continue
        if not all(isinstance(mark.get(k), str) and re.fullmatch("[0-9a-f]{64}", mark[k]) for k in ("group", "png")):
            continue
        if not all(type(mark.get(k)) is int for k in ("offset", "width", "height")):
            continue
        w, h = mark["width"], mark["height"]
        key = f"{prefix}{row['sheet__exam_id']}/{mark['png']}/q{row['number']:03d}.png"
        if row["image_key"] != key or min(w, h) < 1:
            continue
        identity = (_material(item), row["sheet_id"], mark["group"], w, h)
        item["_passage"] = groups.setdefault(identity, Passage(w, h))
        item["_passage_entry"] = (mark["offset"], mark["png"], (index, row["number"]))
