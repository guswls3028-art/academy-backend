"""HWP/HWPX body-question and endnote visual extraction.

Ymath's teacher-authored source links clean body problems to handwritten
solutions with numbered Hangul endnotes. The extractor uses that stable
document structure and never asks AI to infer the problem/solution boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import logging
from pathlib import Path
from pathlib import PurePosixPath
import re
import struct
from xml.etree import ElementTree
import zlib
from zipfile import ZipFile

from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)

_CTRL_HEADER_TAG = 71
_PARA_TEXT_TAG = 67
_SHAPE_PICTURE_TAG = 85
_EQEDIT_TAG = 88
_ENDNOTE_CHID = b"  ne"
_EQUATION_CHID = b"deqe"
_EQUATION_MARKER_START = "\ufff2"
_EQUATION_MARKER_END = "\ufff3"
_PICTURE_MARKER_START = "\ufff4"
_PICTURE_MARKER_END = "\ufff5"
_INLINE_MARKERS = re.compile(r"(\ufff2.*?\ufff3|\ufff4.*?\ufff5|\ufff6[0-7])", re.S)
_STYLE_TOKEN = re.compile(r"\ufff6[0-7]")


def _hwp_styles(ole):
    """DocInfo CHAR_SHAPE flags follow seven language arrays and the base size."""
    if not ole.exists("DocInfo"):
        return {}
    limit = 16 * 1024 * 1024
    raw = ole.openstream("DocInfo").read(limit + 1)
    header = ole.openstream("FileHeader").read(40)
    if len(raw) > limit:
        return {}
    if len(header) >= 40 and header[36] & 1:
        try:
            raw = zlib.decompressobj(-15).decompress(raw, limit + 1)
        except zlib.error:
            return {}
    if len(raw) > limit:
        return {}
    shapes = {}
    for tag, _, payload in _iter_records(raw):
        if tag == 21:
            flags = payload[46] if len(payload) >= 50 else 0
            shapes[len(shapes)] = (flags & 3) | (4 if flags & 12 == 4 else 0)
    return shapes


def _hwpx_styles(archive, names):
    if "Contents/header.xml" not in names:
        return {}
    try:
        root = ElementTree.fromstring(archive.read("Contents/header.xml"))
    except ElementTree.ParseError:
        return {}
    styles = {}
    for char in root.iter():
        if char.tag.rsplit("}", 1)[-1] != "charPr" or "id" not in char.attrib:
            continue
        flags = 0
        for child in char:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "underline" and child.get("type", "").upper() == "BOTTOM":
                flags |= 4
            elif name in ("italic", "bold"):
                flags |= 1 if name == "italic" else 2
        styles[char.attrib["id"]] = flags
    return styles


def _styled_text(value, flags):
    if not flags or not value:
        return value
    return f"\ufff6{flags}{value}\ufff60"



_HWP_PACKED_OVER_RE = re.compile(
    r"(?<=[\d}\)])\s*over\s*(?=[\d{(]|(?:sin|cos|tan)(?:theta|alpha|beta|\s)|[A-Za-z](?![A-Za-z]))"
    r"|(?<=[a-z])\s+over(?=[\d{(])",
    re.I,
)
_MAX_NOTES = 200
_MAX_PICTURES = 500
_MAX_IMAGE_PIXELS = 40_000_000
_MAX_DECOMPRESSED_IMAGE_BYTES = 160 * 1024 * 1024
_MAX_HWPX_ENTRIES = 5_000
_MAX_HWPX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024


@dataclass(frozen=True)
class HwpEndnoteVisual:
    number: int
    png_bytes: bytes
    width: int
    height: int
    picture_count: int
    render_mode: str = "source_image"


@dataclass(frozen=True)
class HwpEndnoteExtraction:
    control_numbers: tuple[int, ...]
    visuals: tuple[HwpEndnoteVisual, ...]
    paired_visuals: tuple[HwpEndnoteVisual, ...] = ()
    problem_visuals: tuple[HwpEndnoteVisual, ...] = ()

    @property
    def missing_visual_numbers(self) -> tuple[int, ...]:
        visual_numbers = {visual.number for visual in self.visuals}
        return tuple(
            number for number in self.control_numbers if number not in visual_numbers
        )

    @property
    def missing_paired_visual_numbers(self) -> tuple[int, ...]:
        visual_numbers = {visual.number for visual in self.paired_visuals}
        return tuple(
            number for number in self.control_numbers if number not in visual_numbers
        )

    @property
    def missing_problem_visual_numbers(self) -> tuple[int, ...]:
        visual_numbers = {visual.number for visual in self.problem_visuals}
        return tuple(
            number for number in self.control_numbers if number not in visual_numbers
        )


@dataclass(frozen=True)
class _HwpEndnoteContent:
    number: int
    paragraphs: tuple[str, ...]
    equation_count: int
    picture_refs: tuple[int | str, ...] = ()


def _iter_records(data: bytes):
    offset = 0
    length = len(data)
    while offset + 4 <= length:
        header = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        tag = header & 0x3FF
        level = (header >> 10) & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if offset + 4 > length:
                return
            size = struct.unpack_from("<I", data, offset)[0]
            offset += 4
        if size < 0 or offset + size > length:
            return
        payload = data[offset : offset + size]
        offset += size
        yield tag, level, payload


def _collect_endnote_picture_ids(records) -> list[tuple[int, list[int]]]:
    """Collect ``(endnote number, BinData ids)`` from decoded HWP records."""
    notes: list[tuple[int, list[int]]] = []
    current_number: int | None = None
    current_level: int | None = None
    current_picture_ids: list[int] = []
    total_picture_count = 0

    def finish() -> None:
        nonlocal current_number, current_level, current_picture_ids, total_picture_count
        remaining = max(_MAX_PICTURES - total_picture_count, 0)
        accepted = current_picture_ids[:remaining]
        if current_number and accepted and len(notes) < _MAX_NOTES:
            notes.append((current_number, accepted))
            total_picture_count += len(accepted)
        current_number = None
        current_level = None
        current_picture_ids = []

    for tag, level, payload in records:
        if current_number is not None and current_level is not None and level <= current_level:
            finish()
        if tag == _CTRL_HEADER_TAG and len(payload) >= 8 and payload[:4] == _ENDNOTE_CHID:
            finish()
            number = struct.unpack_from("<I", payload, 4)[0]
            if 0 < number <= 999:
                current_number = int(number)
                current_level = int(level)
            continue
        if current_number is not None and tag == _SHAPE_PICTURE_TAG and len(payload) >= 73:
            bindata_id = struct.unpack_from("<H", payload, 71)[0]
            if (
                bindata_id
                and bindata_id not in current_picture_ids
                and total_picture_count + len(current_picture_ids) < _MAX_PICTURES
            ):
                current_picture_ids.append(int(bindata_id))
    finish()
    return notes


def _collect_endnote_numbers(records) -> list[int]:
    numbers: list[int] = []
    for tag, _level, payload in records:
        if tag != _CTRL_HEADER_TAG or len(payload) < 8 or payload[:4] != _ENDNOTE_CHID:
            continue
        number = struct.unpack_from("<I", payload, 4)[0]
        if 0 < number <= 999:
            if number in numbers:
                raise ValueError("Duplicate HWP endnote number")
            numbers.append(int(number))
    return numbers


def _decode_hwp_equation(payload: bytes) -> str:
    """Decode the documented EqEdit script stored after the record prefix."""
    if len(payload) < 6:
        return ""
    character_count = struct.unpack_from("<H", payload, 4)[0]
    byte_count = min(character_count * 2, max(len(payload) - 6, 0))
    value = payload[6 : 6 + byte_count].decode("utf-16le", "ignore").strip()
    # Some Hangul builds append an internal text-object sentinel to EqEdit's
    # stored script. It is not authored math and must never reach the preview.
    return re.sub(r"\n+To\n+\d+\s*$", "", value).strip()


def _collapse_spacing(value: str, pattern: str) -> str:
    """Keep answer blanks made of underlined spaces while normalizing ordinary gaps."""
    if "\ufff6" not in value:
        return re.sub(pattern, " ", value)
    pieces = []
    underline = ""
    for piece in _INLINE_MARKERS.split(value):
        if _STYLE_TOKEN.fullmatch(piece):
            underline = piece if int(piece[-1]) & 4 else ""
        elif not underline:
            piece = re.sub(pattern, " ", piece)
        elif piece:
            # Keep trailing answer lines through subsequent strip()/line trims.
            piece = re.sub(r"(?<=[ \t])\n", f"\ufff60\n{underline}", piece)
            if piece.endswith(f"\n{underline}"):
                piece = piece[:-len(underline)]
        pieces.append(piece)
    if underline and pieces[-1].endswith((" ", "\t")):
        pieces.append("\ufff60")
    return "".join(pieces)


def _decode_hwp_paragraph_template(payload: bytes, runs=None) -> tuple[str, int]:
    """Decode ParaText and retain stable slots for native equation controls."""
    source = payload.decode("utf-16le", "ignore")
    output: list[str] = []
    equation_slots = 0
    index = 0
    flags = offset = 0
    run_iter = iter(runs or [])
    change = next(run_iter, None)
    while index < len(source):
        # Run positions count UTF-16 units, including the full inline controls.
        while change and change[0] <= offset:
            if flags != change[1]:
                flags = change[1]
                output.append(f"\ufff6{flags}")
            change = next(run_iter, None)
        character = source[index]
        offset += 2 if ord(character) > 0xFFFF else 1
        code = ord(character)
        if 0 < code < 0x20:
            is_inline = index + 7 < len(source) and source[index + 7] == character
            if is_inline:
                raw_control = source[index : index + 8].encode(
                    "utf-16le", "surrogatepass"
                )
                control_id = raw_control[2:6]
                if control_id == _EQUATION_CHID:
                    output.append(f"\ufff0{equation_slots}\ufff1")
                    equation_slots += 1
                elif code == 0x09:
                    output.append("\t")
                index += 8
                offset += 7
                continue
            if code in {0x0A, 0x0D}:
                output.append("\n")
            elif code == 0x09:
                output.append("\t")
            index += 1
            continue
        output.append(character)
        index += 1
    value = "".join(output)
    value = _collapse_spacing(value, r"[ \t]+")
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip(), equation_slots


def _humanize_hwp_equation(script: str) -> str:
    """Make native HWP equation script readable in a review image.

    The original script remains the source of truth.  This intentionally uses
    conservative presentation substitutions rather than trying to reinterpret
    the mathematics with an AI model.
    """
    value = str(script or "").replace("`", " ").replace("｜", "|")
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*ge(?!q)\s*(?=[A-Za-z0-9(])",
        "≥",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*ne(?!q)\s*(?=[A-Za-z0-9(])",
        "≠",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"((?<![A-Za-z])[A-Za-z0-9]|[})\]])\s*le(?!q)\s*"
        r"(?=(?:alpha|beta|gamma|delta|theta|lambda|mu|pi|sigma|phi|omega|sin|cos|tan|root|sqrt|\{|"
        r"[A-Za-z](?![A-Za-z])))",
        r"\1≤",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*leq\s*(?=[A-Za-z0-9(-])",
        "≤",
        value,
        flags=re.I,
    )
    value = re.sub(r"(?<![A-Za-z])it(?=[A-Za-z-])", "", value, flags=re.I)
    value = re.sub(r"(?<=[0-9])pi(?![A-Za-z])", "π", value, flags=re.I)
    value = re.sub(
        r"(?<![A-Za-z])(sin|cos|tan|log|ln)(?=[A-Za-z])",
        r"\1 ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(alpha|beta|gamma|delta|theta|lambda|mu|pi|sigma|phi|omega|[0-9}\)])"
        r"over(?=[0-9{(])",
        r"\1 over ",
        value,
        flags=re.I,
    )

    value = re.sub(
        r"\broot\s*\{([^{}]+)\}\s*of\s*\{([^{}]+)\}",
        r"√[\1](\2)",
        value,
        flags=re.I,
    )

    fraction_pattern = re.compile(r"\{([^{}]+)\}\s+over\s+\{([^{}]+)\}", re.I)
    root_pattern = re.compile(r"sqrt\s*\{([^{}]+)\}", re.I)
    for _ in range(8):
        updated = fraction_pattern.sub(r"(\1)/(\2)", value)
        updated = root_pattern.sub(r"√(\1)", updated)
        if updated == value:
            break
        value = updated
    value = re.sub(
        r"(?<![A-Za-z0-9])([A-Za-z0-9]+)\s+over\s+([A-Za-z0-9]+)(?![A-Za-z0-9])",
        r"(\1)/(\2)",
        value,
        flags=re.I,
    )
    value = re.sub(r"\brm\s*\{([A-Za-z0-9]+)(?:\}|$)", r"\1", value)

    replacements = {
        "THEREFORE": "∴",
        "BECAUSE": "∵",
        "rarrow": "→",
        "rightarrow": "→",
        "larrow": "←",
        "INF": "∞",
        "GEQ": "≥",
        "LEQ": "≤",
        "NEQ": "≠",
        "TIMES": "×",
        "CDOT": "·",
        "DIVIDE": "÷",
        "PLUSMINUS": "±",
        "ANGLE": "∠",
        "DEG": "°",
        "NEARROW": "↗",
        "SEARROW": "↘",
        "CDOTS": "⋯",
        "LDOTS": "…",
        "BOT": "⊥",
        "CUP": "∪",
        "CAP": "∩",
        "alpha": "α",
        "beta": "β",
        "gamma": "γ",
        "delta": "δ",
        "theta": "θ",
        "lambda": "λ",
        "mu": "μ",
        "pi": "π",
        "sigma": "σ",
        "phi": "φ",
        "omega": "ω",
    }
    for token, replacement in replacements.items():
        value = re.sub(rf"\b{re.escape(token)}\b", replacement, value, flags=re.I)
    value = re.sub(r"\brm\s*\{([^{}]+)\}", r"\1", value, flags=re.I)
    value = re.sub(r"\brm\s*([A-Za-z]+)", r"\1", value, flags=re.I)
    value = re.sub(r"\brm\s*([0-9]+)", r"\1", value, flags=re.I)
    value = re.sub(
        r"(?<![A-Za-z])([A-Za-z])\s*prime(?![A-Za-z])",
        r"\1′",
        value,
        flags=re.I,
    )
    value = re.sub(r"(?<![A-Za-z])sqrt\s*([0-9]+)", r"√\1", value, flags=re.I)
    value = re.sub(r"(?<![A-Za-z])root\s*([0-9]+)", r"√\1", value, flags=re.I)
    value = re.sub(r"(?<![A-Za-z])pile\s*\{[^{}]*\}", "", value, flags=re.I)
    value = re.sub(r"\bcases\b", "", value, flags=re.I)
    value = re.sub(r"(?<![A-Za-z])LEFT(?![A-Za-z])", "", value, flags=re.I)
    value = re.sub(r"(?<![A-Za-z])RIGHT(?![A-Za-z])", "", value, flags=re.I)
    value = re.sub(r"\b(?:it)\b", "", value, flags=re.I)
    value = value.replace("!=", "≠").replace("->", "→").replace("~", " ")
    value = re.sub(r"\bover\b", "/", value, flags=re.I)
    value = value.replace("#", "; ").replace("&", " | ")
    value = re.sub(r"\^\s*\{([^{}]+)\}", r"^(\1)", value)
    value = re.sub(r"_\s*\{([^{}]+)\}", r"_(\1)", value)
    value = value.replace("{", "(").replace("}", ")")
    value = re.sub(r"\s+", " ", value).strip()
    return value


def _fill_equation_slots(template: str, equations: list[str], slot_count: int) -> str:
    value = template
    for index in range(slot_count):
        replacement = (
            f"{_EQUATION_MARKER_START}{equations[index]}{_EQUATION_MARKER_END}"
            if index < len(equations)
            else "[수식 확인 필요]"
        )
        value = value.replace(f"\ufff0{index}\ufff1", replacement, 1)
    if len(equations) > slot_count:
        extras = "\n".join(
            f"{_EQUATION_MARKER_START}{item}{_EQUATION_MARKER_END}"
            for item in equations[slot_count:]
        )
        value = f"{value}\n{extras}" if value else extras
    return value.strip()


_ANSWER_SECTION_RE = re.compile(
    r"^\s*(?:(?:유형\s*출제|DAY\s*\d+\s*[|｜:·-]|[^\n?!.]{1,35}(?:모의고사|시험|평가)\s*(?:제?\s*\d+\s*회차?)?)\s*)?"
    r"정답\s*(?:및|과)?\s*(?:해설|풀이)(?:\s*[|｜:·-]\s*\d+\s*문항)?\s*$", re.I,
)
_EXAM_END = re.compile(r"^\s*(?:※|\*)\s*확인\s*사항\s*$")
# HWP ParaText embeds an extended endnote control in the paragraph
# that owns the mark, even when the author puts it after the stem.
_INLINE_NOTE = re.compile(rb"\x11\x00  ne.{8}\x11\x00", re.S)


def _hwp_body_records(records):
    """Split at the host paragraph, then skip just the nested note subtree."""
    marks = []
    last_text = {}
    for index, (tag, level, payload) in enumerate(records):
        if tag == _PARA_TEXT_TAG:
            last_text[level] = index
        elif tag == 66:  # a new paragraph with no text must not inherit a mark
            last_text.pop(level + 1, None)
        elif tag == _CTRL_HEADER_TAG and len(payload) >= 8 and payload[:4] == _ENDNOTE_CHID:
            host = last_text.pop(level, None)
            if host is None or not _INLINE_NOTE.search(records[host][2]) or (marks and host <= marks[-1][1]):
                host = index
            marks.append((host, index, level, struct.unpack_from("<I", payload, 4)[0]))

    for j, (host, index, level, number) in enumerate(marks):
        if not 0 < number <= 999:
            continue
        end = marks[j + 1][0] if j + 1 < len(marks) else len(records)
        start = index + 1
        while start < end and records[start][1] > level:
            start += 1
        yield number, records[host:index] + records[start:end]


def _before_answer_section(records):
    # Discard the entire appendix, including its table and picture controls.
    # A check-list by itself can be part of a question, so require a later key.
    possible_end = None
    answer_sheet = False
    for index, (tag, _, payload) in enumerate(records):
        if tag != _PARA_TEXT_TAG:
            continue
        text, _ = _decode_hwp_paragraph_template(payload)
        if _ANSWER_SECTION_RE.fullmatch(text):
            return records[:possible_end if possible_end is not None and answer_sheet else index]
        if _EXAM_END.fullmatch(text):
            possible_end, answer_sheet = index, False
        elif possible_end is not None:
            if re.search(r"[①-⑳]", text):
                possible_end = None
            elif re.search(r"답안지.*(?:기입|표기|확인|작성)", text):
                answer_sheet = True
    return records


def _content_from_hwp_records(
    number: int,
    records: list[tuple[int, int, bytes]],
    *,
    stop_at_answer_section: bool = False,
    styles=None,
) -> _HwpEndnoteContent:
    holders: list[dict[str, object]] = []
    stack: list[dict[str, object]] = []
    picture_refs: list[int] = []
    if stop_at_answer_section:
        records = _before_answer_section(records)
    # TABLE and its LIST_HEADER cells encode row/column before the cell
    # paragraphs. Keep row labels beside their values, not on unrelated lines.
    table_level = table_index = cell = None
    for index, (tag, level, payload) in enumerate(records):
        if table_level is not None and level < table_level:
            table_level = cell = None
        if tag == 77:
            table_level, table_index, cell = level, index, None
        elif tag == 72 and level == table_level and len(payload) >= 32:
            col, row = struct.unpack_from("<HH", payload, 8)
            cell = (table_index, row, col)
        if tag == _PARA_TEXT_TAG:
            while stack and int(stack[-1]["level"]) >= level:
                stack.pop()
            template, slot_count = _decode_hwp_paragraph_template(payload)
            holder: dict[str, object] = {
                "level": level,
                "payload": payload,
                "cell": cell,
                "template": template,
                "slot_count": slot_count,
                "equations": [],
            }
            holders.append(holder)
            stack.append(holder)
        elif tag == 68 and styles and stack and stack[-1]["level"] == level and len(payload) % 8 == 0:
            runs = [(pos, styles.get(shape, 0)) for pos, shape in struct.iter_unpack("<II", payload)]
            if any(flags for _, flags in runs):
                holder = stack[-1]
                holder["template"], _ = _decode_hwp_paragraph_template(holder["payload"], runs)
        elif tag == _EQEDIT_TAG:
            while stack and int(stack[-1]["level"]) >= level:
                stack.pop()
            script = _decode_hwp_equation(payload)
            if script and stack:
                equations = stack[-1]["equations"]
                assert isinstance(equations, list)
                equations.append(script)
        elif tag == _SHAPE_PICTURE_TAG and len(payload) >= 73:
            picture_id = int(struct.unpack_from("<H", payload, 71)[0])
            if picture_id and picture_id not in picture_refs:
                picture_refs.append(picture_id)

    paragraphs: list[str] = []
    equation_count = 0
    previous_cell = None
    for holder in holders:
        equations = holder["equations"]
        assert isinstance(equations, list)
        value = _fill_equation_slots(
            str(holder["template"]),
            equations,
            int(holder["slot_count"]),
        )
        equation_count += len(equations)
        if value:
            cell = holder["cell"]
            if cell and previous_cell and cell[:2] == previous_cell[:2]:
                joiner = " " if cell == previous_cell else " | "
                # Styles are scoped to a paragraph in the source file.
                last_styles = _STYLE_TOKEN.findall(paragraphs[-1])
                if last_styles and last_styles[-1] != "￶0":
                    paragraphs[-1] += "￶0"
                paragraphs[-1] += joiner + value
            else:
                paragraphs.append(value)
            previous_cell = cell
    return _HwpEndnoteContent(
        number=number,
        paragraphs=tuple(paragraphs),
        equation_count=equation_count,
        picture_refs=tuple(picture_refs),
    )


def _collect_endnote_contents(records, styles=None) -> list[_HwpEndnoteContent]:
    """Collect numbered legacy-HWP endnote text and EqEdit scripts in order."""
    notes: list[_HwpEndnoteContent] = []
    current_number: int | None = None
    current_level: int | None = None
    note_records: list[tuple[int, int, bytes]] = []

    def finish_note() -> None:
        nonlocal current_number, current_level, note_records
        if current_number is None:
            return
        notes.append(_content_from_hwp_records(current_number, note_records, styles=styles))
        current_number = None
        current_level = None
        note_records = []

    for tag, level, payload in records:
        if current_number is not None and current_level is not None and level <= current_level:
            finish_note()
        if tag == _CTRL_HEADER_TAG and len(payload) >= 8 and payload[:4] == _ENDNOTE_CHID:
            finish_note()
            number = struct.unpack_from("<I", payload, 4)[0]
            if 0 < number <= 999 and len(notes) < _MAX_NOTES:
                current_number = int(number)
                current_level = int(level)
            continue
        if current_number is not None:
            note_records.append((tag, level, payload))
    finish_note()
    return notes


def _collect_hwp_question_contents(records, styles=None) -> list[_HwpEndnoteContent]:
    """Keep the marked paragraph with its own body, including styled runs."""
    questions = []
    for number, body in _hwp_body_records(list(records)):
        content = _content_from_hwp_records(
            number, body, stop_at_answer_section=True, styles=styles,
        )
        if content.paragraphs or content.picture_refs:
            questions.append(content)
            if len(questions) >= _MAX_NOTES:
                break
    return questions


def _read_body_sections(ole) -> list[bytes]:
    header = ole.openstream("FileHeader").read()
    compressed = len(header) >= 40 and bool(struct.unpack_from("<I", header, 36)[0] & 1)
    section_names = sorted(
        (
            "/".join(parts)
            for parts in ole.listdir(streams=True, storages=False)
            if len(parts) == 2 and parts[0] == "BodyText" and parts[1].startswith("Section")
        ),
        key=lambda value: int(value.rsplit("Section", 1)[1]),
    )
    sections: list[bytes] = []
    for name in section_names:
        data = ole.openstream(name).read()
        if compressed:
            data = zlib.decompress(data, -15)
        sections.append(data)
    return sections


def _bindata_streams_by_id(ole) -> dict[int, str]:
    streams: dict[int, str] = {}
    for parts in ole.listdir(streams=True, storages=False):
        if len(parts) != 2 or parts[0] != "BinData":
            continue
        stem = parts[1].split(".", 1)[0]
        if not stem.upper().startswith("BIN"):
            continue
        try:
            streams[int(stem[3:], 16)] = "/".join(parts)
        except ValueError:
            continue
    return streams


def _inflate_picture(raw: bytes) -> bytes | None:
    try:
        inflater = zlib.decompressobj(-15)
        decoded = inflater.decompress(raw, _MAX_DECOMPRESSED_IMAGE_BYTES + 1)
        if len(decoded) > _MAX_DECOMPRESSED_IMAGE_BYTES or not inflater.eof:
            return None
        return decoded
    except zlib.error:
        return None


def _load_picture(raw: bytes) -> Image.Image | None:
    candidates = (raw, _inflate_picture(raw))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            with Image.open(BytesIO(candidate)) as source:
                if source.width * source.height > _MAX_IMAGE_PIXELS:
                    return None
                return ImageOps.exif_transpose(source).convert("RGB")
        except Exception:
            continue
    return None


def _stack_as_png(images: list[Image.Image]) -> tuple[bytes, int, int]:
    width = max(image.width for image in images)
    height = sum(image.height for image in images)
    if width * height > _MAX_IMAGE_PIXELS:
        raise ValueError("HWP 해설 이미지가 안전 처리 한도를 초과했습니다.")
    canvas = Image.new("RGB", (width, height), "white")
    y = 0
    for image in images:
        canvas.paste(image, ((width - image.width) // 2, y))
        y += image.height
    output = BytesIO()
    # Teacher handwriting images are large and plentiful. Low compression keeps
    # worker latency bounded; R2/CDN compression is not worth holding the job.
    canvas.save(output, format="PNG", compress_level=2)
    data = output.getvalue()
    canvas.close()
    return data, width, height


def _load_review_font(size: int, *, bold: bool = False):
    filename = "NotoSansKR-Bold.ttf" if bold else "NotoSansKR-Regular.ttf"
    repository_root = Path(__file__).resolve().parents[3]
    candidates = (
        repository_root / "apps" / "domains" / "assets" / "omr" / "renderer" / "fonts" / filename,
        Path("/usr/share/fonts/truetype/noto") / filename,
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("C:/Windows/Fonts/malgunbd.ttf" if bold else "C:/Windows/Fonts/malgun.ttf"),
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            return ImageFont.truetype(str(candidate), size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap_review_text(
    draw: ImageDraw.ImageDraw | None,
    value: str,
    *,
    font,
    max_width: int,
    span_width=None,
) -> list[str]:
    """Find breaks in visible text, including across style changes and embedded objects."""
    from bisect import bisect_right

    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if span_width is None:
        def span_width(start, end):
            left, _, right, _ = draw.textbbox((0, 0), text[start:end], font=font)
            return right - left

    # English words (including apostrophes and hyphens) stay intact. Korean
    # syllables and inline objects permit breaks, except next to punctuation.
    token = re.compile(r"[^ \t\u00a0가-힣①-⑳❶-❿\ufffc]+|[가-힣①-⑳❶-❿\ufffc]|\u00a0+")
    label = re.compile(r"[①-⑳❶-❿]|\(?\d{1,3}[.)]|\([A-Za-z]\)")
    opening = "([<{‘“〈《「『【（"
    closing = ".,?!:;…%)]}>’”〉》」』】、。！？，：；）"
    probe = max(1, 2 * max_width // font.size)
    lines: list[str] = []
    for source in re.finditer(r"(?m)^[^\n]*", text):
        start, stop = source.span()
        breaks = []
        glue_next = False
        for match in token.finditer(text, start, stop):
            word = match[0]
            quote = word in {'"', "'"}
            opens_quote = quote and (match.start() == start or text[match.start() - 1].isspace())
            if breaks and (glue_next or word[0] in closing or (quote and not opens_quote)):
                breaks.pop()
            breaks.append(match.end())
            if not word.isspace():
                glue_next = opens_quote or word[-1] in opening or label.fullmatch(word)
        if not breaks:
            lines.append("")
            continue
        stop = breaks[-1]
        while start < stop:
            # Bound each probe to roughly a line, even for long unbroken text.
            # Measure complete runs so kerning, bearings and italics all count.
            low, high = start, min(start + probe, stop)
            while span_width(start, high) <= max_width:
                low = high
                if high == stop:
                    break
                high = min(stop, high + high - start)
            while high - low > 1:
                mid = (low + high) // 2
                if span_width(start, mid) <= max_width:
                    low = mid
                else:
                    high = mid
            index = bisect_right(breaks, low)
            if index and breaks[index - 1] > start:
                cut = breaks[index - 1]
            else:
                # A word wider than the entire cell has to be split.
                cut = max(start + 1, low)
                while cut > start + 1 and cut < stop and (text[cut] in closing or text[cut - 1] in opening):
                    cut -= 1
            lines.append(text[start:cut])
            start = cut
            while start < stop and text[start] in " \t":
                start += 1
    return lines or [""]


def _find_matching_brace(value: str, start: int, *, reverse: bool = False) -> int:
    depth = 0
    indexes = range(start, -1, -1) if reverse else range(start, len(value))
    opening, closing = ("}", "{") if reverse else ("{", "}")
    for index in indexes:
        character = value[index]
        if character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if depth == 0:
                return index
    return -1


def _replace_hwp_fractions(value: str) -> str:
    """Replace brace-delimited HWP ``over`` forms, including nested groups."""
    search_from = 0
    while True:
        match = re.search(r"\bover\b", value[search_from:], flags=re.I)
        if not match:
            return value
        over_start = search_from + match.start()
        over_end = search_from + match.end()
        left_end = over_start - 1
        while left_end >= 0 and value[left_end].isspace():
            left_end -= 1
        right_start = over_end
        while right_start < len(value) and value[right_start].isspace():
            right_start += 1
        if left_end < 0 or right_start >= len(value):
            search_from = over_end
            continue
        if value[left_end] == "}":
            left_start = _find_matching_brace(value, left_end, reverse=True)
            numerator = (
                _replace_hwp_fractions(value[left_start + 1 : left_end])
                if left_start >= 0
                else ""
            )
        else:
            left_match = re.search(r"[A-Za-z0-9]+$", value[: left_end + 1])
            left_start = left_match.start() if left_match else -1
            numerator = left_match.group(0) if left_match else ""

        if value[right_start] == "{":
            right_end = _find_matching_brace(value, right_start)
            denominator = (
                _replace_hwp_fractions(value[right_start + 1 : right_end])
                if right_end >= 0
                else ""
            )
        else:
            right_match = re.match(r"[A-Za-z0-9]+", value[right_start:])
            right_end = (
                right_start + right_match.end() - 1 if right_match else -1
            )
            denominator = right_match.group(0) if right_match else ""

        if left_start < 0 or right_end < 0 or not numerator or not denominator:
            search_from = over_end
            continue
        replacement = rf"\frac{{{numerator}}}{{{denominator}}}"
        value = value[:left_start] + replacement + value[right_end + 1 :]
        search_from = max(left_start - 1, 0)


def _split_hwp_top_level(value: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for index, character in enumerate(value):
        if character == "{":
            depth += 1
        elif character == "}":
            depth = max(depth - 1, 0)
        elif character == delimiter and depth == 0:
            parts.append(value[start:index])
            start = index + 1
    parts.append(value[start:])
    return parts


def _replace_hwp_cases(value: str) -> str:
    search_from = 0
    while True:
        match = re.search(r"\bcases\s*\{", value[search_from:], flags=re.I)
        if not match:
            return value
        start = search_from + match.start()
        brace_start = search_from + match.end() - 1
        brace_end = _find_matching_brace(value, brace_start)
        if brace_end < 0:
            return value
        rows = []
        for raw_row in _split_hwp_top_level(
            value[brace_start + 1 : brace_end],
            "#",
        ):
            columns = [
                column
                for column in _split_hwp_top_level(raw_row, "&")
                if column.strip()
            ]
            rows.append(r",\;".join(columns))
        replacement = r"\left\{ " + r";\quad ".join(rows) + r" \right."
        value = value[:start] + replacement + value[brace_end + 1 :]
        search_from = start + len(replacement)


def _hwp_equation_to_mathtext(script: str) -> str:
    value = str(script or "").replace("`", " ").replace("｜", "|")
    value = _HWP_PACKED_OVER_RE.sub(" over ", value)
    value = re.sub(r"\bover\s+(sin|cos|tan)\s*(theta|alpha|beta)\b", r"over {\1 \2}", value, flags=re.I)
    value = re.sub(r"\b(pi|(?:sqrt|root)\s*\d+)\s+over\b", r"{\1} over", value, flags=re.I)
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*ge(?!q)\s*(?=[A-Za-z0-9(])",
        lambda _match: r"\geq ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*ne(?!q)\s*(?=[A-Za-z0-9(])",
        lambda _match: r"\neq ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"((?<![A-Za-z])[A-Za-z0-9]|[})\]])\s*le(?!q)\s*"
        r"(?=(?:alpha|beta|gamma|delta|theta|lambda|mu|pi|sigma|phi|omega|sin|cos|tan|root|sqrt|\{|"
        r"[A-Za-z](?![A-Za-z])))",
        lambda match: f"{match.group(1)}\\leq ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<=[A-Za-z0-9)\]])\s*leq\s*(?=[A-Za-z0-9(-])",
        lambda _match: r"\leq ",
        value,
        flags=re.I,
    )
    value = re.sub(r"(?<![A-Za-z])it(?=[A-Za-z-])", "", value, flags=re.I)
    value = re.sub(
        r"(?<=[0-9])pi(?![A-Za-z])",
        lambda _match: r"\pi",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<![A-Za-z])(sin|cos|tan|log|ln)(?=[A-Za-z])",
        r"\1 ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<![A-Za-z0-9])([A-Za-z0-9]+)\s+over\s+([A-Za-z0-9]+)(?![A-Za-z0-9])",
        lambda match: rf"\frac{{{match.group(1)}}}{{{match.group(2)}}}",
        value,
        flags=re.I,
    )
    value = _replace_hwp_fractions(value)
    value = re.sub(
        r"\broot\s*\{([^{}]+)\}\s*of\s*\{([^{}]+)\}",
        r"\\sqrt[\1]{\2}",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"\brm\s*\{([A-Za-z0-9]+)(?:\}|$)",
        r"\\mathrm{\1}",
        value,
    )
    value = re.sub(r"\brm\s*\{([^{}]+)\}", r"\\mathrm{\1}", value)
    value = re.sub(r"\brm\s*([A-Za-z]+)", r"\\mathrm{\1}", value)
    value = re.sub(r"\brm\s*([0-9]+)", r"\1", value)
    value = value.replace("또는", r"\mathrm{or}")
    value = re.sub(
        r"(?<![A-Za-z])sqrt\s*([0-9]+)",
        lambda match: rf"\sqrt{{{match.group(1)}}}",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<![A-Za-z])root\s*([0-9]+)",
        lambda match: rf"\sqrt{{{match.group(1)}}}",
        value,
        flags=re.I,
    )
    value = re.sub(r"(?<![A-Za-z])pile\s*\{[^{}]*\}", "", value, flags=re.I)

    value = _replace_hwp_cases(value)
    replacements = {
        "THEREFORE": r"\therefore",
        "BECAUSE": r"\because",
        "rarrow": r"\rightarrow",
        "rightarrow": r"\rightarrow",
        "larrow": r"\leftarrow",
        "INF": r"\infty",
        "GEQ": r"\geq",
        "LEQ": r"\leq",
        "NEQ": r"\neq",
        "TIMES": r"\times",
        "CDOT": r"\cdot",
        "DIVIDE": r"\div",
        "PLUSMINUS": r"\pm",
        "ANGLE": r"\angle",
        "DEG": r"^{\circ}",
        "NEARROW": r"\nearrow",
        "SEARROW": r"\searrow",
        "CUP": r"\cup",
        "CAP": r"\cap",
        "alpha": r"\alpha",
        "beta": r"\beta",
        "gamma": r"\gamma",
        "delta": r"\delta",
        "theta": r"\theta",
        "lambda": r"\lambda",
        "mu": r"\mu",
        "pi": r"\pi",
        "sigma": r"\sigma",
        "phi": r"\phi",
        "omega": r"\omega",
    }
    for token, replacement in replacements.items():
        value = re.sub(
            rf"(?<![A-Za-z\\]){re.escape(token)}(?![A-Za-z])",
            lambda _match: replacement,
            value,
            flags=re.I,
        )
    for operator in (
        "lim",
        "sum",
        "int",
        "sqrt",
        "sin",
        "cos",
        "tan",
        "log",
        "ln",
        "cdots",
        "ldots",
    ):
        value = re.sub(
            rf"(?<!\\)\b{operator}\b",
            lambda _match, name=operator: f"\\{name}",
            value,
            flags=re.I,
        )
    value = re.sub(
        r"(?<![A-Za-z\\])LEFT(?![A-Za-z])",
        lambda _match: r"\left",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"(?<![A-Za-z\\])RIGHT(?![A-Za-z])",
        lambda _match: r"\right",
        value,
        flags=re.I,
    )
    value = re.sub(r"\\left\s*\{", lambda _match: r"\left\{", value)
    value = re.sub(r"\\right\s*\}", lambda _match: r"\right\}", value)
    value = re.sub(r"\\left\s*\|", lambda _match: r"\left|", value)
    value = re.sub(r"\\right\s*\|", lambda _match: r"\right|", value)
    value = re.sub(r"\\right\.\s*\\right\.", lambda _match: r"\right.", value)
    value = re.sub(
        r"(?<![A-Za-z])([A-Za-z])\s*prime(?![A-Za-z])",
        lambda match: rf"{match.group(1)}^{{\prime}}",
        value,
        flags=re.I,
    )
    value = re.sub(r"\b(?:it)\b", "", value, flags=re.I)
    value = value.replace("!=", r"\neq").replace("->", r"\rightarrow")
    value = value.replace("~", r"\;")
    value = value.replace("#", r"\quad;\quad").replace("&", r"\quad|\quad")
    value = re.sub(r"\bmatrix\s*\{", r"\\left( ", value, flags=re.I)
    value = re.sub(r"(?<!\\)\bbar\b", lambda _match: r"\overline", value, flags=re.I)
    value = re.sub(r"\\sqrt\s*\(([^()]*)\)", r"\\sqrt{\1}", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def _equation_requires_text_render(script: str) -> bool:
    return any(
        "\u3130" <= character <= "\u318f" or "\uac00" <= character <= "\ud7a3"
        for character in str(script or "")
    )


def _render_equation_text(script: str, *, font_size: int) -> Image.Image:
    fallback = _humanize_hwp_equation(script)
    font = _load_review_font(font_size)
    scratch = Image.new("RGB", (10, 10), "white")
    draw = ImageDraw.Draw(scratch)
    box = draw.textbbox((0, 0), fallback, font=font)
    scratch.close()
    canvas = Image.new("RGB", (max(box[2] + 8, 16), max(box[3] - box[1] + 8, 16)), "white")
    ImageDraw.Draw(canvas).text((4, 4 - box[1]), fallback, font=font, fill="#111827")
    return canvas


def _render_equation_image(script: str, *, font_size: int = 26) -> Image.Image:
    if _equation_requires_text_render(script):
        return _render_equation_text(script, font_size=font_size)
    output = BytesIO()
    try:
        from matplotlib.font_manager import FontProperties
        from matplotlib.mathtext import math_to_image

        latex = _hwp_equation_to_mathtext(script)
        math_to_image(
            f"${latex}$",
            output,
            prop=FontProperties(size=font_size),
            dpi=120,
            format="png",
            color="#111827",
        )
        output.seek(0)
        with Image.open(output) as source:
            rgba = source.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, "white")
            canvas.paste(rgba, mask=rgba.getchannel("A"))
            rgba.close()
            return canvas
    except Exception:
        logger.info(
            "HWP_EQUATION_MATHTEXT_FALLBACK | script=%r",
            str(script or "")[:160],
        )
        return _render_equation_text(script, font_size=font_size)


def _render_text_fragment(value: str, *, font, flags=0, size_only=False):
    """Measure and draw with identical ink bounds and a shared baseline."""
    from math import ceil

    text = str(value or "").replace("\u00a0", " ").replace("⬇️", "↓").replace("⬇", "↓")
    if not text:
        return (0, 0) if size_only else None
    left, ink_top, right, bottom = font.getbbox(text)
    ascent, descent = font.getmetrics()
    left, top = min(0, left), min(0, ink_top)
    width = max(1, right - left)
    height = max(ascent + descent, bottom) - top + 6
    # Tilt only the ink bounds. Blank margins must not displace punctuation
    # or change the length of a styled, empty answer line.
    shear = 0.18 if flags & 1 and not text.isspace() else 0
    extra = ceil((bottom - ink_top) * shear)
    if size_only:
        return width + extra, height
    image = Image.new("RGB", (width, height), "white")
    ImageDraw.Draw(image).text((-left, 3 - top), text, font=font, fill="#111827")
    if shear:
        with image as source:
            image = source.transform(
                (width + extra, height), Image.Transform.AFFINE,
                (1, shear, -(3 - top + bottom) * shear, 0, 1, 0),
                Image.Resampling.BICUBIC, fillcolor="white",
            )
    if flags & 4:
        ImageDraw.Draw(image).line((0, height - 3, width - 1, height - 3), fill="#111827", width=2)
    return image


def _render_paragraph_flow(paragraph: str, *, font, max_width: int, inline_pictures=None) -> Image.Image:
    from bisect import bisect_right
    from functools import lru_cache

    # Each embedded object occupies one position in the visible text. Styling
    # is retained separately, so a run boundary adds no gap or line break.
    inset = min(3, max_width // 10)
    available = max_width - inset * 2
    texts = []
    starts = [0]
    runs = []
    flags = 0
    fonts = {0: font}
    for part in _INLINE_MARKERS.split(paragraph):
        if not part:
            continue
        if _STYLE_TOKEN.fullmatch(part):
            flags = int(part[-1])
            if flags & 2 and 2 not in fonts:
                fonts[2] = _load_review_font(font.size, bold=True)
            continue
        image = None
        # Leave room for a choice label and punctuation beside a wide object.
        limit = available if part == paragraph else max(1, available // 2, available - 3 * font.size)
        if part.startswith(_EQUATION_MARKER_START) and part.endswith(_EQUATION_MARKER_END):
            image = _render_equation_image(part[1:-1])
        elif part.startswith(_PICTURE_MARKER_START) and part.endswith(_PICTURE_MARKER_END):
            image = inline_pictures[part[1:-1]].copy()
            if " | " in paragraph:
                separator, _ = _render_text_fragment(" | ", font=font, size_only=True)
                limit = max(1, (available - 2 * separator) // 3)
        if image is not None:
            image.thumbnail((limit, image.height), Image.Resampling.LANCZOS)
            part = "\ufffc"
        else:
            # Underlined spaces are answer blanks, including at line ends.
            part = part.replace("\u2003", "    ").replace("\u2002", "  ").replace("\t", "    ")
            part = part.replace("\r\n", "\n").replace("\r", "\n")
            if flags & 4:
                part = part.replace(" ", "\u00a0")
        texts.append(part)
        runs.append((flags, image))
        starts.append(starts[-1] + len(part))

    text = "".join(texts)

    def fragments(start, end):
        index = bisect_right(starts, start) - 1
        while start < end:
            stop = min(end, starts[index + 1])
            style, image = runs[index]
            yield text[start:stop], style, image
            start = stop
            index += 1

    @lru_cache(maxsize=256)
    def size(value, style):
        return _render_text_fragment(value, font=fonts[style & 2], flags=style, size_only=True)

    def span_width(start, end):
        return sum(image.width if image else size(value, style)[0]
                   for value, style, image in fragments(start, end))

    try:
        lines = _wrap_review_text(None, text, font=font, max_width=available, span_width=span_width)
        rows = []
        offset = 0
        for line in lines:
            start = text.index(line, offset)
            offset = start + len(line)
            height = max((image.height if image else size(value, style)[1]
                          for value, style, image in fragments(start, offset)), default=font.size)
            rows.append((start, offset, height))
        row_gap = 12
        total = sum(height for _, _, height in rows) + row_gap * (len(rows) - 1)
        if total * max_width > _MAX_IMAGE_PIXELS:
            raise ValueError("HWP 원문 재현 이미지가 안전 처리 한도를 초과했습니다.")
        canvas = Image.new("RGB", (max_width, total), "white")
        y = 0
        for start, end, height in rows:
            x = inset
            for value, style, image in fragments(start, end):
                tile = image or _render_text_fragment(value, font=fonts[style & 2], flags=style)
                if tile.width > available:  # A single glyph in a very narrow table cell.
                    tile.thumbnail((available, height), Image.Resampling.LANCZOS)
                canvas.paste(tile, (x, y + height - tile.height))
                x += tile.width
                if image is None:
                    tile.close()
            y += height + row_gap
        return canvas
    finally:
        for _, image in runs:
            if image is not None:
                image.close()


def _render_source_content(
    *,
    content: _HwpEndnoteContent,
    images: list[Image.Image],
    label: str,
    inline_pictures=None,
) -> tuple[bytes, int, int]:
    """Render source text, native equations, and source images for review."""
    width = 1600
    margin = 72
    body_font = _load_review_font(34)
    label_font = _load_review_font(24, bold=True)
    scratch = Image.new("RGB", (width, 200), "white")
    draw = ImageDraw.Draw(scratch)
    label_line_height = max(36, int(draw.textbbox((0, 0), "가Ag", font=label_font)[3] * 1.35))
    max_text_width = width - (margin * 2)
    paragraph_images = [
        _render_paragraph_flow(
            paragraph,
            font=body_font,
            max_width=max_text_width,
            inline_pictures=inline_pictures,
        )
        for paragraph in content.paragraphs
        if paragraph.strip()
    ]

    scaled_images: list[tuple[Image.Image, int, int]] = []
    for image in images:
        scale = min(max_text_width / max(image.width, 1), 1.0)
        target_width = max(1, round(image.width * scale))
        target_height = max(1, round(image.height * scale))
        scaled_images.append((image, target_width, target_height))

    height = margin + label_line_height + 28
    height += sum(image.height + 22 for image in paragraph_images)
    if scaled_images:
        height += 18
        height += sum(item[2] + 28 for item in scaled_images)
    height += margin
    if width * height > _MAX_IMAGE_PIXELS:
        raise ValueError("HWP 원문 재현 이미지가 안전 처리 한도를 초과했습니다.")

    canvas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(canvas)
    y = margin
    draw.rounded_rectangle(
        (margin, y, width - margin, y + label_line_height + 12),
        radius=12,
        fill="#f3f5f8",
    )
    draw.text(
        (margin + 20, y + 4),
        label,
        font=label_font,
        fill="#394150",
    )
    y += label_line_height + 28
    for paragraph_image in paragraph_images:
        canvas.paste(paragraph_image, (margin, y))
        y += paragraph_image.height + 22
        paragraph_image.close()
    if scaled_images:
        draw.line((margin, y, width - margin, y), fill="#d7dce3", width=2)
        y += 18
        for image, target_width, target_height in scaled_images:
            rendered = image
            if (target_width, target_height) != image.size:
                rendered = image.resize((target_width, target_height), Image.Resampling.LANCZOS)
            canvas.paste(rendered, ((width - target_width) // 2, y))
            if rendered is not image:
                rendered.close()
            y += target_height + 28

    output = BytesIO()
    canvas.save(output, format="PNG", compress_level=2)
    data = output.getvalue()
    canvas.close()
    scratch.close()
    return data, width, height


def _render_endnote_content(
    *,
    content: _HwpEndnoteContent,
    images: list[Image.Image],
) -> tuple[bytes, int, int]:
    # Legacy HWP picture controls are not reliably scoped to their numbered
    # endnote. Some teacher files attach a cover or neighboring questions to a
    # perfectly numbered text/equation note. The exact note body is therefore
    # the safe default; raw pictures are retained separately as review evidence.
    return _render_source_content(
        content=content,
        images=[],
        label=f"미주 {content.number}번 · 선생님 원문(문자·수식 재현)",
    )


def _render_problem_content(
    *,
    content: _HwpEndnoteContent,
    images: list[Image.Image],
) -> tuple[bytes, int, int]:
    inline_pictures = None
    if any(_PICTURE_MARKER_START in paragraph for paragraph in content.paragraphs):
        inline_pictures = dict(zip(content.picture_refs, images, strict=True))
    return _render_source_content(
        content=content,
        images=[] if inline_pictures is not None else images,
        label=f"{content.number}번 · 한글 본문 원문(문자·수식·삽화 재현)",
        inline_pictures=inline_pictures,
    )


def extract_hwp_endnotes(
    path: str,
    *,
    include_paired_reconstruction: bool = False,
    include_problem_reconstruction: bool = False,
) -> HwpEndnoteExtraction:
    """Return legacy HWP endnote coverage and source visuals."""
    import olefile

    if not olefile.isOleFile(path):
        raise ValueError("지원되는 HWP 5.x 문서가 아닙니다.")

    with olefile.OleFileIO(path) as ole:
        notes: list[tuple[int, list[int]]] = []
        contents: list[_HwpEndnoteContent] = []
        problem_contents: list[_HwpEndnoteContent] = []
        control_numbers: list[int] = []
        styles = _hwp_styles(ole) if include_problem_reconstruction or include_paired_reconstruction else {}
        for section in _read_body_sections(ole):
            records = list(_iter_records(section))
            notes.extend(_collect_endnote_picture_ids(iter(records)))
            if include_paired_reconstruction:
                contents.extend(_collect_endnote_contents(iter(records), styles))
            if include_problem_reconstruction:
                problem_contents.extend(_collect_hwp_question_contents(iter(records), styles))
            for number in _collect_endnote_numbers(iter(records)):
                if number in control_numbers:
                    raise ValueError("Duplicate HWP endnote number")
                control_numbers.append(number)
        streams = _bindata_streams_by_id(ole)
        visuals: list[HwpEndnoteVisual] = []
        paired_visuals: list[HwpEndnoteVisual] = []
        problem_visuals: list[HwpEndnoteVisual] = []
        seen_numbers: set[int] = set()
        picture_ids_by_number = {number: picture_ids for number, picture_ids in notes}
        content_by_number = {content.number: content for content in contents}
        for number in control_numbers:
            if number in seen_numbers:
                logger.warning("HWP_ENDNOTE_DUPLICATE_NUMBER | number=%s", number)
                continue
            picture_ids = picture_ids_by_number.get(number, [])
            images = []
            for picture_id in picture_ids:
                stream_name = streams.get(picture_id)
                if not stream_name:
                    continue
                image = _load_picture(ole.openstream(stream_name).read())
                if image is not None:
                    images.append(image)
            try:
                if images:
                    png_bytes, width, height = _stack_as_png(images)
                    visuals.append(
                        HwpEndnoteVisual(
                            number=number,
                            png_bytes=png_bytes,
                            width=width,
                            height=height,
                            picture_count=len(images),
                        )
                    )
                content = content_by_number.get(number)
                if include_paired_reconstruction and content and content.paragraphs:
                    png_bytes, width, height = _render_endnote_content(
                        content=content,
                        images=images,
                    )
                    paired_visuals.append(
                        HwpEndnoteVisual(
                            number=number,
                            png_bytes=png_bytes,
                            width=width,
                            height=height,
                            picture_count=0,
                            render_mode="source_content_reconstruction",
                        )
                    )
                elif include_paired_reconstruction and images:
                    paired_visuals.append(visuals[-1])
            finally:
                for image in images:
                    image.close()
            seen_numbers.add(number)
        if include_problem_reconstruction:
            problem_content_by_number = {
                content.number: content for content in problem_contents
            }
            for number in control_numbers:
                content = problem_content_by_number.get(number)
                if content is None:
                    continue
                images = []
                for picture_ref in content.picture_refs:
                    if not isinstance(picture_ref, int):
                        continue
                    stream_name = streams.get(picture_ref)
                    if not stream_name:
                        continue
                    image = _load_picture(ole.openstream(stream_name).read())
                    if image is not None:
                        images.append(image)
                try:
                    png_bytes, width, height = _render_problem_content(
                        content=content,
                        images=images,
                    )
                    problem_visuals.append(
                        HwpEndnoteVisual(
                            number=number,
                            png_bytes=png_bytes,
                            width=width,
                            height=height,
                            picture_count=len(images),
                            render_mode="source_body_reconstruction",
                        )
                    )
                finally:
                    for image in images:
                        image.close()
    return HwpEndnoteExtraction(
        control_numbers=tuple(control_numbers),
        visuals=tuple(sorted(visuals, key=lambda item: item.number)),
        paired_visuals=tuple(sorted(paired_visuals, key=lambda item: item.number)),
        problem_visuals=tuple(sorted(problem_visuals, key=lambda item: item.number)),
    )


def extract_hwp_endnote_visuals(path: str) -> list[HwpEndnoteVisual]:
    """Return teacher-authored legacy HWP endnote visuals by note number."""
    return list(extract_hwp_endnotes(path).visuals)


def _safe_hwpx_entries(archive: ZipFile):
    entries = archive.infolist()
    if len(entries) > _MAX_HWPX_ENTRIES:
        raise ValueError("HWPX 항목 수가 안전 처리 한도를 초과했습니다.")
    if sum(max(0, entry.file_size) for entry in entries) > _MAX_HWPX_UNCOMPRESSED_BYTES:
        raise ValueError("HWPX 압축 해제 크기가 안전 처리 한도를 초과했습니다.")
    for entry in entries:
        path = PurePosixPath(entry.filename)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("안전하지 않은 HWPX 경로가 포함되어 있습니다.")
    return entries


def _hwpx_body_content(element: ElementTree.Element, *, inline_images=False, styles=None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    parts: list[str] = []
    image_refs: list[str] = []

    def walk(node: ElementTree.Element, flags=0) -> None:
        name = node.tag.rsplit("}", 1)[-1]
        if name == "endNote" and node is not element:
            return
        if name == "run" and styles:
            flags = styles.get(node.get("charPrIDRef"), 0)
        if name == "t":
            parts.append(_styled_text(str(node.text or ""), flags))
            for child in node:
                walk(child, flags)
                parts.append(_styled_text(str(child.tail or ""), flags))
            return
        if name == "equation":
            script = next(
                (
                    str(item.text or "").strip()
                    for item in node.iter()
                    if item.tag.rsplit("}", 1)[-1] == "script" and item.text
                ),
                "",
            )
            if script:
                parts.append(f"{_EQUATION_MARKER_START}{script}{_EQUATION_MARKER_END}")
            return
        if name == "img":
            image_ref = str(node.attrib.get("binaryItemIDRef") or "").strip().lower()
            if image_ref and image_ref not in image_refs:
                image_refs.append(image_ref)
            if image_ref and inline_images:
                parts.append(f"{_PICTURE_MARKER_START}{image_ref}{_PICTURE_MARKER_END}")
            return
        if name == "tab":
            parts.append("\u2003\u2003")
            return
        if name == "lineBreak":
            parts.append("\n")
            return
        if name == "tr":
            cells = [child for child in node if child.tag.rsplit("}", 1)[-1] == "tc"]
            if len(cells) > 1:
                values = []
                for cell in cells:
                    start = len(parts)
                    walk(cell)
                    values.append(" / ".join(line.strip() for line in "".join(parts[start:]).splitlines() if line.strip()))
                    del parts[start:]
                row = " | ".join(values).strip(" |")
                if row:
                    parts.extend(("\n", row, "\n"))
                return
        for child in node:
            walk(child, flags)
            parts.append(str(child.tail or ""))
        if name in {"p", "tr"}:
            parts.append("\n")

    walk(element)
    value = "".join(parts)
    value = _collapse_spacing(value, r"[ \u00a0]+")
    value = re.sub(r"(?m)^([①-⑳])[ \t]*\n(?=[^①-⑳\n])", r"\1 ", value)
    value = re.sub(r" *\n *", "\n", value)
    paragraphs = tuple(line.strip() for line in value.splitlines() if line.strip())
    return paragraphs, tuple(image_refs)


def _is_full_page_picture(paragraph, page_size):
    # Only a complete paper-relative page, never a flow diagram in a choice.
    if not page_size or not all(page_size):
        return False
    for picture in paragraph.iter():
        if picture.tag.rsplit("}", 1)[-1] != "pic":
            continue
        parts = {node.tag.rsplit("}", 1)[-1]: node.attrib for node in picture}
        pos, size = parts.get("pos", {}), parts.get("sz", {})
        if (pos.get("vertRelTo") == pos.get("horzRelTo") == "PAPER"
                and pos.get("treatAsChar") == "0"
                and (size.get("width"), size.get("height")) == page_size):
            return True
    return False


def _collect_hwpx_question_contents(
    roots: list[ElementTree.Element], styles=None,
) -> list[_HwpEndnoteContent]:
    questions: list[_HwpEndnoteContent] = []
    current_number: int | None = None
    current_blocks: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def finish_question() -> None:
        nonlocal current_number, current_blocks
        if current_number is not None and current_blocks:
            paragraphs = tuple(line for body, _ in current_blocks for line in body)
            image_refs = tuple(dict.fromkeys(ref for _, refs in current_blocks for ref in refs))
            questions.append(
                _HwpEndnoteContent(
                    number=current_number,
                    paragraphs=paragraphs,
                    equation_count=sum(
                        paragraph.count(_EQUATION_MARKER_START) for paragraph in paragraphs
                    ),
                    picture_refs=image_refs,
                )
            )
        current_number = None
        current_blocks = []

    page_picture = False
    for root in roots:
        page_size = next(((node.get("width"), node.get("height")) for node in root.iter()
                          if node.tag.rsplit("}", 1)[-1] == "pagePr"), None)
        paragraphs = [
            child for child in root if child.tag.rsplit("}", 1)[-1] == "p"
        ]
        for paragraph in paragraphs:
            endnotes = [
                item
                for item in paragraph.iter()
                if item.tag.rsplit("}", 1)[-1] == "endNote"
            ]
            body, image_refs = _hwpx_body_content(paragraph, inline_images=True, styles=styles)
            if endnotes:
                page_picture = False
                leading = []
                # Some authoring templates attach the numbered note to the
                # follow-up prompt after the question's graph/table rather
                # than to the first paragraph. A verified five-choice block
                # gives the previous question an explicit end boundary.
                if current_blocks and body and _STYLE_TOKEN.sub("", body[0]).startswith(("이에 대한 ", "이를 바탕으로 ")):
                    markers = ""
                    for index, (lines, _) in enumerate(current_blocks):
                        markers = (markers + "".join(re.findall(r"[①-⑤]", "".join(lines))))[-5:]
                        if markers == "①②③④⑤" and index < len(current_blocks) - 1:
                            trailing = current_blocks[index + 1:]
                            first_text = next((line for text, _ in trailing for line in text), "")
                            if _STYLE_TOKEN.sub("", first_text).startswith(("그림", "표", "다음", "자료")):
                                leading = trailing
                                current_blocks = current_blocks[:index + 1]
                            break
                finish_question()
                raw_number = str(endnotes[0].attrib.get("number") or "")
                if raw_number.isdigit() and 0 < int(raw_number) <= 999:
                    current_number = int(raw_number)
                    current_blocks = leading
            if current_number is None:
                continue
            answer_heading = next((i for i, value in enumerate(body)
                                   if _ANSWER_SECTION_RE.fullmatch(_STYLE_TOKEN.sub("", value))), None)
            if answer_heading is not None:
                # A stand-alone response sheet may be a single bitmap on the
                # page between the completed choices and the printed key.
                if (not answer_heading and page_picture and current_blocks
                        and paragraph.get("pageBreak") == "1"):
                    choices = "".join(line for lines, _ in current_blocks[:-1] for line in lines)
                    if "".join(re.findall(r"[①-⑤]", choices)).endswith("①②③④⑤"):
                        current_blocks.pop()
                if answer_heading:
                    body = body[:answer_heading]
                    image_refs = tuple(ref for ref in image_refs if any(
                        f"{_PICTURE_MARKER_START}{ref}{_PICTURE_MARKER_END}" in line for line in body
                    ))
                    current_blocks.append((body, image_refs))
                finish_question()
                return questions
            if body or image_refs:
                page_picture = (
                    paragraph.get("pageBreak") == "1" and len(image_refs) == 1
                    and tuple(_STYLE_TOKEN.sub("", line) for line in body)
                    == (f"{_PICTURE_MARKER_START}{image_refs[0]}{_PICTURE_MARKER_END}",)
                    and _is_full_page_picture(paragraph, page_size)
                )
                current_blocks.append((body, image_refs))
    finish_question()
    return questions


def extract_hwpx_endnotes(
    path: str,
    *,
    include_paired_reconstruction: bool = False,
    include_problem_reconstruction: bool = False,
) -> HwpEndnoteExtraction:
    """Return HWPX endnote visuals without rewriting the source document."""
    with ZipFile(path) as archive:
        entries = _safe_hwpx_entries(archive)
        names = {entry.filename for entry in entries}
        styles = _hwpx_styles(archive, names) if include_problem_reconstruction or include_paired_reconstruction else {}
        image_members = {
            PurePosixPath(name).stem.lower(): name
            for name in names
            if PurePosixPath(name).parts[:1] == ("BinData",)
        }
        section_names = sorted(
            (
                name
                for name in names
                if PurePosixPath(name).parts[:1] == ("Contents",)
                and PurePosixPath(name).name.lower().startswith("section")
                and PurePosixPath(name).suffix.lower() == ".xml"
            ),
            key=lambda name: int(
                "".join(character for character in PurePosixPath(name).stem if character.isdigit())
                or "0"
            ),
        )
        control_numbers: list[int] = []
        visuals: list[HwpEndnoteVisual] = []
        paired_visuals: list[HwpEndnoteVisual] = []
        seen_numbers: set[int] = set()
        duplicate_numbers: set[int] = set()
        total_picture_count = 0
        roots: list[ElementTree.Element] = []

        for section_name in section_names:
            try:
                root = ElementTree.fromstring(archive.read(section_name))
            except ElementTree.ParseError:
                continue
            roots.append(root)
            for endnote in root.iter():
                if endnote.tag.rsplit("}", 1)[-1] != "endNote":
                    continue
                raw_number = str(endnote.attrib.get("number") or "")
                if not raw_number.isdigit():
                    continue
                number = int(raw_number)
                if not 0 < number <= 999:
                    continue
                if number not in control_numbers:
                    control_numbers.append(number)
                if number in seen_numbers:
                    duplicate_numbers.add(number)
                    continue
                if len(seen_numbers) >= _MAX_NOTES:
                    continue
                seen_numbers.add(number)

                image_refs = []
                for element in endnote.iter():
                    if element.tag.rsplit("}", 1)[-1] != "img":
                        continue
                    image_ref = str(element.attrib.get("binaryItemIDRef") or "").strip()
                    if image_ref and image_ref.lower() not in image_refs:
                        image_refs.append(image_ref.lower())

                remaining = max(_MAX_PICTURES - total_picture_count, 0)
                images = []
                for image_ref in image_refs[:remaining]:
                    member_name = image_members.get(image_ref)
                    if not member_name:
                        continue
                    image = _load_picture(archive.read(member_name))
                    if image is not None:
                        images.append(image)
                try:
                    original = None
                    if images:
                        png_bytes, width, height = _stack_as_png(images)
                        original = HwpEndnoteVisual(number, png_bytes, width, height, len(images))
                        visuals.append(original)
                    if include_paired_reconstruction and len(images) == len(image_refs):
                        paragraphs, _ = _hwpx_body_content(endnote, styles=styles)
                        if paragraphs:
                            # Multi-cell equations/tables need their native layout. Flattening
                            # cells into consecutive paragraphs can change an explanation.
                            if any(
                                sum(node.tag.rsplit("}", 1)[-1] == "tc" for node in table.iter()) > 1
                                for table in endnote.iter() if table.tag.rsplit("}", 1)[-1] == "tbl"
                            ):
                                continue
                            content = _HwpEndnoteContent(
                                number=number, paragraphs=paragraphs,
                                equation_count=sum(p.count(_EQUATION_MARKER_START) for p in paragraphs),
                            )
                            png_bytes, width, height = _render_source_content(
                                content=content, images=images,
                                label=f"미주 {number}번 · 선생님 원문(문자·수식·삽화 재현)",
                            )
                            paired_visuals.append(HwpEndnoteVisual(
                                number, png_bytes, width, height, len(images), "source_content_reconstruction",
                            ))
                        elif original is not None:
                            paired_visuals.append(original)
                finally:
                    for image in images:
                        image.close()
                    total_picture_count += len(images)

        problem_visuals: list[HwpEndnoteVisual] = []
        if include_problem_reconstruction and len(control_numbers) <= _MAX_NOTES:
            for content in _collect_hwpx_question_contents(roots, styles):
                images = []
                for picture_ref in content.picture_refs:
                    if not isinstance(picture_ref, str):
                        continue
                    member_name = image_members.get(picture_ref)
                    if not member_name:
                        continue
                    image = _load_picture(archive.read(member_name))
                    if image is not None:
                        images.append(image)
                try:
                    if len(images) != len(content.picture_refs):
                        continue
                    png_bytes, width, height = _render_problem_content(
                        content=content,
                        images=images,
                    )
                    problem_visuals.append(
                        HwpEndnoteVisual(
                            number=content.number,
                            png_bytes=png_bytes,
                            width=width,
                            height=height,
                            picture_count=len(images),
                            render_mode="source_body_reconstruction",
                        )
                    )
                finally:
                    for image in images:
                        image.close()

    return HwpEndnoteExtraction(
        control_numbers=tuple(control_numbers),
        visuals=tuple(sorted(visuals, key=lambda item: item.number)),
        paired_visuals=tuple(sorted(
            (item for item in (paired_visuals if include_paired_reconstruction else visuals)
             if item.number not in duplicate_numbers),
            key=lambda item: item.number,
        )),
        problem_visuals=tuple(sorted(problem_visuals, key=lambda item: item.number)),
    )


def extract_document_endnotes(
    path: str,
    filename: str,
    *,
    include_paired_reconstruction: bool = False,
    include_problem_reconstruction: bool = False,
) -> HwpEndnoteExtraction:
    suffix = PurePosixPath(str(filename or "").lower()).suffix
    if suffix == ".hwp":
        return extract_hwp_endnotes(
            path,
            include_paired_reconstruction=include_paired_reconstruction,
            include_problem_reconstruction=include_problem_reconstruction,
        )
    if suffix == ".hwpx":
        return extract_hwpx_endnotes(
            path,
            include_paired_reconstruction=include_paired_reconstruction,
            include_problem_reconstruction=include_problem_reconstruction,
        )
    raise ValueError("HWP 또는 HWPX 파일이 필요합니다.")


def crop_problem_from_endnote(png_bytes: bytes, ratio: float = 0.3) -> bytes:
    """Crop the problem area from the top; the full visual remains the solution."""
    safe_ratio = min(max(float(ratio), 0.08), 0.98)
    with Image.open(BytesIO(png_bytes)) as source:
        image = source.convert("RGB")
        bottom = max(1, round(image.height * safe_ratio))
        crop = image.crop((0, 0, image.width, bottom))
        output = BytesIO()
        crop.save(output, format="PNG", compress_level=2)
        return output.getvalue()
