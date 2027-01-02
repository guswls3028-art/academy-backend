"""Ordered workbook keys. A slash separates slots, a pipe only aliases one slot."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

_LABELS = {"[순서]": "order", "[어법·주제]": "grammar", "[빈칸]": "blank"}
_WORDS = re.compile(r"[^\W\d_]+(?:[-'’ ][^\W\d_]+)*")


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).lower().split())


def _order(text: str) -> tuple[str, ...]:
    if not re.fullmatch(r"[bcd](?:\s*[-→/]?\s*[bcd]){2}", text):
        return ()
    letters = tuple(re.findall("[bcd]", text))
    return letters if len(set(letters)) == 3 else ()


def has_workbook_label(value) -> bool:
    return isinstance(value, str) and value.strip().startswith(tuple(_LABELS))


def submitted_slots(answer, answer_format: str) -> tuple[str, ...]:
    if not isinstance(answer, str) or len(answer) > 1000 or "|" in answer:
        return ()
    text = _normalize(answer)
    if answer_format == "workbook:order:3":
        return _order(text)
    slots = tuple(piece.strip() for piece in text.split("/"))
    if not all(slots) or not answer_format.endswith(f":{len(slots)}"):
        return ()
    return slots


@dataclass(frozen=True)
class WorkbookKey:
    kind: str
    slots: tuple[tuple[str, ...], ...]

    @property
    def answer_format(self) -> str:
        return f"workbook:{self.kind}:{len(self.slots)}"

    def matches(self, answer) -> bool:
        parts = submitted_slots(answer, self.answer_format)
        return bool(parts) and all(value in choices for value, choices in zip(parts, self.slots, strict=True))


def parse_workbook_key(value) -> WorkbookKey | None:
    if not has_workbook_label(value) or len(value) > 500:
        return None
    label, _, body = _normalize(value).partition(" ")
    kind = _LABELS.get(label)
    if not kind:
        return None
    if kind == "order":
        letters = _order(body)
        return WorkbookKey(kind, tuple((letter,) for letter in letters)) if letters else None
    slots = tuple(tuple(word.strip() for word in field.split("|")) for field in body.split("/"))
    if not 2 <= len(slots) <= 40 or (kind == "grammar" and len(slots) != 12):
        return None
    if any(not _WORDS.fullmatch(word) for field in slots for word in field):
        return None
    return WorkbookKey(kind, slots)
