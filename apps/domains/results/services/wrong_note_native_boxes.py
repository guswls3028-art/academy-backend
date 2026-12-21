"""Place editable HWPX drawings on the paper without reflowing the uploaded master."""

from copy import deepcopy

from lxml import etree

from apps.domains.results.services.wrong_note_hwpx_merge import HH, HP


PAGE_NOTICE = "편집 가능한 한 쪽짜리 한글 양식을 선택하세요. 용지 설정과 쪽 나눔을 확인해 주세요."
FONT_HEIGHTS = (1100, 900, 700, 500)  # HWPUNIT, 100 per point


def paper_size(section):
    pages = section.findall(f".//{HP}secPr/{HP}pagePr")
    if (len(pages) != 1 or any(p.get("pageBreak", "0") not in {"0", "false"}
                               for p in section.findall(HP + "p"))):
        raise ValueError(PAGE_NOTICE)
    page = pages[0]
    try:
        width, height = int(page.get("width", "")), int(page.get("height", ""))
    except ValueError:
        raise ValueError(PAGE_NOTICE) from None
    if not (1 <= width <= 2**31 - 1 and 1 <= height <= 2**31 - 1):
        raise ValueError(PAGE_NOTICE)
    if page.get("landscape", "WIDELY") not in {"WIDELY", "NARROWLY"}:
        raise ValueError(PAGE_NOTICE)
    if page.get("landscape") == "NARROWLY":
        return height, width
    return width, height


def _text_styles(header):
    # Add a fixed set, even for image-only pages. All students in a batch must
    # have the same header even if one needs a longer name or a text fallback.
    styles = header.find(f"{HH}refList/{HH}charProperties")
    if styles is None or not len(styles):
        raise ValueError(PAGE_NOTICE)
    next_id = max(int(s.get("id")) for s in styles) + 1
    sizes = {}
    for height in FONT_HEIGHTS:
        style = deepcopy(styles[0])
        style.attrib.update(dict(id=str(next_id), height=str(height), textColor="#14263B", shadeColor="none"))
        styles.append(style)
        sizes[height] = str(next_id)
        next_id += 1
    styles.set("itemCnt", str(len(styles)))
    return sizes


def _textbox(paragraph, field, value, width, height, styles):
    # Leave room for line spacing. Never silently crop an answer or explanation.
    lines = value.splitlines()
    for size in FONT_HEIGHTS:
        columns = int(width / (1.1 * size))
        if not columns:
            continue
        rows = sum(max(1, (len(line) + columns - 1) // columns) for line in lines)
        block_height = rows * size * 16 // 10
        if block_height <= height:
            break
    else:
        raise ValueError(f"{field} 내용이 길어 칸에 들어가지 않습니다. 영역을 넓히거나 기본 양식을 선택하세요.")
    shape = paragraph.add_rectangle(width, height, treat_as_char=False, line_width="0").element
    shape.find(HP + "lineShape").set("style", "NONE")
    text = etree.Element(HP + "drawText", lastWidth=str(width), name="", editable="0")
    shape.insert(shape.index(shape.find(HP + "shadow")), text)
    # With no saved line segments, some readers start CENTER text at the
    # midpoint of the box. Center the whole reserved block with a top inset.
    inset = (height - block_height) // 2
    body = etree.SubElement(text, HP + "subList", id="", textDirection="HORIZONTAL", lineWrap="BREAK",
                            vertAlign="TOP", linkListIDRef="0", linkListNextIDRef="0", textWidth="0",
                            textHeight="0", hasTextRef="0", hasNumRef="0")
    for line in lines:
        p = etree.SubElement(body, HP + "p", id="0", paraPrIDRef="0", styleIDRef="0",
                             pageBreak="0", columnBreak="0", merged="0")
        etree.SubElement(etree.SubElement(p, HP + "run", charPrIDRef=styles[size]), HP + "t").text = line
    etree.SubElement(text, HP + "textMargin", left="0", right="0", top=str(inset), bottom="0")
    return shape


class PaperBoxes:
    def __init__(self, master, boxes, output):
        page_width, page_height = paper_size(master)
        self.rects = {
            field: (round(x * page_width), round(y * page_height), round(w * page_width), round(h * page_height))
            for field, (x, y, w, h) in boxes.items()
        }
        if any(min(width, height) < 1 for _, _, width, height in self.rects.values()):
            raise ValueError(PAGE_NOTICE)
        self.output = output
        self.styles = _text_styles(output.header)
        self.z_order = 1 + max((int(node.get("zOrder")) for node in master.iterfind(".//*[@zOrder]")), default=0)

    def fill(self, section, values, visuals, drawing):
        anchor = section.find(HP + "p")
        paragraph = drawing.sections[0].paragraphs[0]
        segment = anchor.find(HP + "linesegarray")
        for z, (field, (x, y, width, height)) in enumerate(self.rects.items(), self.z_order):
            image = visuals.get(field)
            if image:
                w, h = image["width_px"], image["height_px"]
                scale = min(width / w, height / h)
                w, h = max(1, round(w * scale)), max(1, round(h * scale))
                x, y = x + (width - w) // 2, y + (height - h) // 2
                ref = self.output.add_image_bytes(image["data"])
                shape = paragraph.add_picture(ref, width=w, height=h, treat_as_char=False).element
            elif values[field]:
                shape = _textbox(paragraph, field, values[field], width, height, self.styles)
            else:
                continue
            shape.attrib.update(dict(zOrder=str(z), textWrap="IN_FRONT_OF_TEXT", textFlow="BOTH_SIDES"))
            shape.find(HP + "pos").attrib.update(dict(
                flowWithText="0", allowOverlap="1", horzRelTo="PAPER", vertRelTo="PAPER",
                horzOffset=str(x), vertOffset=str(y),
            ))
            # Move the drawing's own run, leaving no empty runs in the scratch document.
            if segment is not None:
                segment.addprevious(shape.getparent())
            else:
                anchor.append(shape.getparent())
