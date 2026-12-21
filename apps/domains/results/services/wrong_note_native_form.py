"""Fill an editable, single-section HWPX master, rebuilding the package with local parts only."""

import io
import re
import zipfile
from copy import deepcopy

from hwpx import HwpxDocument
from hwpx.opc.security import guard_zip_file
from lxml import etree

from apps.domains.results.services.wrong_note_hwpx_merge import (
    CONTENT, HEADER, HP, HS, MEDIA, OPF, _CombinedDocument, _equation_text, _serialize, _xml,
)
from apps.domains.results.services.wrong_note_native_boxes import PaperBoxes

SECTION = "Contents/section0.xml"
FIELDS = {"학생명", "문항번호", "제목", "학원명", "시험명", "차시", "정답", "문제", "해설", "풀이안내", "순번", "총문항"}
SLOT = re.compile(r"\{\{([^{}]{1,48})\}\}")
IMAGES = {"문제", "해설"}
NOTICE = "편집 가능한 한 구역짜리 HWPX에서 문제 영역을 지정하거나 {{문제}}를 별도 문단에 한 번 넣어 주세요."


def sample_hwpx(accent="#1D3957", space=32):
    """A real, reusable master. Tables, title, caption and response lines are native controls."""
    from apps.domains.results.services.wrong_note_document_options import light_background

    if light_background(accent):
        accent = "#" + "".join(f"{int(accent[i:i+2], 16)//2:02X}" for i in (1, 3, 5))
    with HwpxDocument.new() as doc:
        top = doc.sections[0].paragraphs[0]
        margin = top.element.find(".//" + HP + "margin")
        margin.attrib.update(dict(left="5102", right="5102", top="4252", bottom="4252", header="0", footer="0"))
        top.add_run("{{학원명}}     /     REVIEW    {{순번}}   —   {{총문항}}", bold=True, size=10, color=accent)
        doc.add_paragraph().add_run("{{제목}}", size=20, color=accent, bold=True)
        band = doc.add_table(1, 3, width=49000, height=3400)
        band.set_column_widths([30, 36, 34])
        for i, text in enumerate(("{{학생명}}", "{{차시}}", "{{문항번호}}")):
            band.set_cell_shading(0, i, "#EAF0F6" if i != 2 else accent)
            p = band.cell(0, i).paragraphs[0]
            p.add_run(text, bold=True, size=11, color=accent if i != 2 else "#FFFFFF")
        doc.add_paragraph().add_run("{{시험명}}", size=11, color="#55667A")
        doc.add_paragraph("{{문제}}")
        doc.add_paragraph().add_run("RETRY     {{풀이안내}}", bold=True, color=accent, size=11)
        if space:
            # A single empty, editable cell is the student's writing area.
            memo = doc.add_table(1, 1, width=49000, height=max(1700, round(space * 283.46)))
            memo.set_cell_shading(0, 0, "#F5F7FA")
        doc.add_paragraph().add_run("CHECK     정답   {{정답}}", size=11, bold=True, color=accent)
        doc.add_paragraph("{{해설}}")
        return doc.to_bytes()


def blank_hwpx():
    """A reusable one-page paper with two editable, unmarked cells."""
    with HwpxDocument.new() as doc:
        top = doc.sections[0].paragraphs[0]
        top.add_run("나의 오답노트", bold=True, size=16, color="#355275")
        doc.add_paragraph("이름                              날짜")
        for label in ("문제 다시 풀기", "해설 확인하기"):
            doc.add_paragraph().add_run(label, color="#355275", bold=True)
            table = doc.add_table(1, 1, width=42000, height=23200)
            table.set_cell_shading(0, 0, "#EFF6FC")
        return doc.to_bytes()


def _verify_xml(root):
    prohibited = {"ole", "script", "video", "audio", "flash", "formobject", "fieldbegin",
                  "fieldend", "hyperlink", "connectline", "trackchange", "embeddedobject"}
    for el in root.iter():
        if _equation_text(el):
            continue
        if not isinstance(el.tag, str) or etree.QName(el).localname.lower() in prohibited:
            raise ValueError("외부 연결, 필드, 동영상이나 실행 개체가 없는 한글 양식을 선택하세요.")
        for attr, value in el.attrib.items():
            if attr == "href" and not value:
                continue
            if attr == HP + "required-namespace" and value.startswith("http://www.hancom.co.kr/hwpml/"):
                continue
            if (etree.QName(attr).localname.lower() in {"href", "src", "link", "fileurl", "script"}
                    or value.lower().startswith(("file:", "http:", "https:", "javascript:", "data:", "\\\\"))):
                raise ValueError("외부 파일 연결을 제거하고 다시 시도하세요.")


def _text_groups(section):
    for p in section.iter(HP + "p"):
        nodes = p.findall(HP + "run/" + HP + "t")
        text = "".join(n.text or "" for n in nodes)
        if "{{" in text:
            yield p, nodes, text


def _marker_fields(src):
    fields = []
    for _, _, text in _text_groups(src):
        for match in SLOT.finditer(text):
            key = match[1]
            if key not in FIELDS or (key in IMAGES and text.strip() != match[0]):
                raise ValueError("지원하지 않는 표시가 있거나 문제·해설과 같은 줄에 글자가 있습니다.")
            fields.append(key)
    if fields.count("문제") != 1 or fields.count("해설") > 1:
        raise ValueError(NOTICE)
    return fields


def _parse(template, out, boxes=None):
    guard_zip_file(template)
    entries = template.infolist()
    if (len(entries) > 128 or len({i.filename.casefold() for i in entries}) != len(entries)
            or sum(i.file_size for i in entries) > 16 * 1024 * 1024
            or any(i.flag_bits & 1 for i in entries)
            or template.read("mimetype").strip() != b"application/hwp+zip"
            or [n for n in template.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)] != [SECTION]):
        raise ValueError(NOTICE)
    src = _xml(template, SECTION)
    if src.tag != HS + "sec" or src.find(HP + "p") is None or len(_serialize(src)) > 512 * 1024:
        raise ValueError(NOTICE)
    _verify_xml(src)
    _verify_xml(_xml(template, HEADER))
    fields = list(boxes) if boxes else _marker_fields(src)
    content = _xml(template, CONTENT)
    images = {}
    for item in content.findall(f"{OPF}manifest/{OPF}item"):
        href = item.get("href", "")
        if MEDIA.fullmatch(href):
            images[item.get("id")] = out._add_image(template, href)
    out._check_header(template, images)
    for el in src.iter():
        if "binaryItemIDRef" in el.attrib:
            el.set("binaryItemIDRef", images[el.get("binaryItemIDRef")])
    return src, fields, PaperBoxes(src, boxes, out) if boxes else None


def validate_hwpx(raw, boxes=None):
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(io.BytesIO(), "w") as dest:
        _, keys, _ = _parse(source, _CombinedDocument(dest), boxes)
        return {"boxes": boxes} if boxes else {"fields": sorted(set(keys))}


def _inline_visual(doc, node, visual, key, out, fallback):
    """Use a native as-character image, honoring the available cell width."""
    if not visual:
        node.text = "등록된 문제 이미지가 없습니다." if key == "문제" else fallback
        return
    ref = out.add_image_bytes(visual["data"])
    w, h = visual["width_px"], visual["height_px"]
    width, height = 46000, 30000 if key == "문제" else 13000
    for cell in node.iterancestors(HP + "tc"):
        size = cell.find(HP + "cellSz")
        if size is not None:
            width = min(width, max(1000, int(size.get("width")) - 1200))
            available = int(size.get("height")) - 650
            if available > 3500:
                height = min(height, available)
    scale = min(width / w, height / h)
    par = doc.sections[0].paragraphs[0]
    pic = par.add_picture(ref, width=max(1, round(w*scale)), height=max(1, round(h*scale)))
    target = node.getparent()
    target.replace(node, pic.element)


def _fill(section, values, visuals, drawing, out):
    # Resolve across adjacent text runs without modifying surrounding styles.
    for _, nodes, text in list(_text_groups(section)):
        matches = list(SLOT.finditer(text))
        if not matches:
            continue
        if matches[0][1] in IMAGES:
            for node in nodes:
                node.text = ""
            key = matches[0][1]
            _inline_visual(drawing, nodes[0], visuals.get(key), key, out, values.get(key, ""))
            continue
        for match in reversed(matches):
            pos = 0
            for node in nodes:
                current = node.text or ""
                end = pos + len(current)
                if pos < match.end() and end > match.start():
                    value = values[match[1]] if pos <= match.start() else ""
                    node.text = current[:max(0, match.start()-pos)] + value + current[match.end()-pos:]
                pos = end
    for segment in section.findall(".//" + HP + "linesegarray"):
        segment.getparent().remove(segment)


def fill_hwpx(raw, pages, check_time, *, boxes=None):
    data = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(
        data, "w", compression=zipfile.ZIP_DEFLATED,
    ) as dest, HwpxDocument.new() as drawing:
        out = _CombinedDocument(dest)
        master, fields, layout = _parse(source, out, boxes)
        for i, (values, visuals) in enumerate(pages):
            check_time()
            section = deepcopy(master)
            if layout:
                layout.fill(section, values, visuals, drawing)
            else:
                _fill(section, values, visuals, drawing, out)
            out._remap(section, {v[0]: v[0] for v in out.media.values()})
            if i:
                section.find(HP + "p").set("pageBreak", "1")
            name = f"Contents/section{i}.xml"
            dest.writestr(name, _serialize(section))
            etree.SubElement(out.manifest, OPF + "item",
                             id=f"section{i}", href=name, attrib={"media-type": "application/xml"})
            etree.SubElement(out.spine, OPF + "itemref", idref=f"section{i}", linear="yes")
            out.sections += 1
            out.preview.append(" · ".join(values[k] for k in ("학생명", "제목", "문항번호") if k in fields))
            if data.tell() > 45 * 1024 * 1024:
                raise ValueError("선택한 문항의 이미지가 너무 많습니다. 차시 범위를 줄여 주세요.")
        out.finish()
    return data.getvalue()
