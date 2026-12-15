"""Print selected sections of the teacher's analysis workbook in workbook order."""

from io import BytesIO
from pathlib import Path

from openpyxl.cell.cell import MergedCell
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from apps.domains.results.services.exam_result_excel_import import ExamResultWorkbookError

_SHEETS = {
    "summary": "시험 요약",
    "questions": "문항 우선순위",
    "trends": "성적 추이",
    "ranking": "학생별 등수",
    "answers": "학생별 답안",
}
_REGULAR = "ExamAnalysisRegular"
_BOLD = "ExamAnalysisBold"
_INK = "#192E4B"
_BLUE = "#2156AA"
_MUTED = "#4F647D"
_MARGIN = 30
_ANSWER_GROUP = 9


def select_sheets(value: str) -> list[str]:
    keys = value.split(",")
    if len(set(keys)) != len(keys) or not set(keys).issubset(_SHEETS):
        raise ExamResultWorkbookError("인쇄할 시트를 다시 선택해 주세요.")
    return [name for key, name in _SHEETS.items() if key in keys]


def _lines(value, width, size, font=_REGULAR):
    """Wrap plain text by embedded glyph widths, including unspaced Korean."""
    face = pdfmetrics.getFont(font).face
    limit = width * 1000 / size
    lines = []
    for paragraph in str(value).expandtabs(2).splitlines() or [""]:
        start = 0
        used = 0
        for index, char in enumerate(paragraph):
            advance = face.charWidths.get(ord(char), face.defaultWidth)
            if used + advance > limit and index > start:
                lines.append(paragraph[start:index])
                start = index
                used = 0
            used += advance
        lines.append(paragraph[start:])
    return lines


def _text(pdf, x, y, value, size=9, color=_INK, *, bold=False, centered=False):
    pdf.setFont(_BOLD if bold else _REGULAR, size)
    pdf.setFillColor(color)
    draw = pdf.drawCentredString if centered else pdf.drawString
    draw(x, y, str(value))


def _box(pdf, x, top, width, height, color):
    pdf.setFillColor(color)
    pdf.rect(x, top - height, width, height, stroke=0, fill=1)


def _display(cell):
    value = cell.value
    if value is None:
        return ""
    if not isinstance(value, (float, int)):
        return value
    if cell.number_format == "0.0%":
        return f"{value:.1%}"
    if cell.number_format == '0.0"%"':
        return f"{value:.1f}%"
    if cell.number_format.startswith("+0.0"):
        label = f"{value:+.1f}" if value else "0.0"
        return label + ("%p" if "%p" in cell.number_format else "")
    return str(value)


def _start_page(pdf, sheet, suffix=""):
    width, height = A4 if sheet.title == "문항 우선순위" else landscape(A4)
    pdf.setPageSize((width, height))
    inner = width - 2 * _MARGIN
    _box(pdf, _MARGIN, height - 24, 30, 3, _BLUE)
    _text(pdf, _MARGIN + 38, height - 29, f"{sheet.title}{suffix}", 9, _BLUE, bold=True)
    _text(pdf, _MARGIN, 18, "교직원용     /     전체 강의", 8, _MUTED)
    _text(pdf, width - _MARGIN - 16, 18, str(pdf.getPageNumber()), 9, _MUTED, centered=True)
    y = height - 55
    title = " ".join(sheet["A1"].value.split())
    size = 17 if len(title) < 80 else 12
    for line in _lines(title, inner, size, _BOLD):
        _text(pdf, _MARGIN, y, line, size, bold=True)
        y -= size + 4
    for row in (3, 4):
        if sheet.cell(row, 1).value:
            for line in _lines(" ".join(sheet.cell(row, 1).value.split()), inner, 9):
                _text(pdf, _MARGIN, y, line, 9, _MUTED)
                y -= 13
    return inner, y - 8


def _summary(pdf, sheet):
    width, top = _start_page(pdf, sheet)
    # The summary's twelve metrics and five bands come from the same cells as Excel.
    for i in range(12):
        row, col = 6 + 2 * (i // 4), 1 + 2 * (i % 4)
        x = _MARGIN + (i % 4) * width / 4
        y = top - (i // 4) * 51
        _box(pdf, x, y, width / 4 - 4, 47, "#EAF1FB" if i < 4 else "#F2F5F9")
        _text(pdf, x + 11, y - 15, sheet.cell(row, col).value, 9, _MUTED)
        _text(pdf, x + 11, y - 36, sheet.cell(row + 1, col).value, 13, _BLUE if i < 4 else _INK, bold=True)

    y = top - 185
    right = _MARGIN + width * 0.54
    _text(pdf, _MARGIN, y, sheet["A13"].value, 12, bold=True)
    _text(pdf, right, y, sheet["A23"].value, 12, bold=True)
    largest = max(sheet.cell(row, 2).value for row in range(15, 20)) or 1
    for offset in range(5):
        row = 15 + offset
        count = sheet.cell(row, 2).value
        base = y - 37 - 32 * offset
        _text(pdf, _MARGIN, base, sheet.cell(row, 1).value)
        _box(pdf, _MARGIN + 65, base + 10, 230, 12, "#EAF1FB")
        _box(pdf, _MARGIN + 65, base + 10, 230 * count / largest, 12, _BLUE)
        _text(pdf, _MARGIN + 303, base, f"{count}명  {_display(sheet.cell(row, 3))}", bold=True)
    if sheet["D15"].value:
        _text(pdf, _MARGIN, y - 194, sheet["D15"].value, color=_MUTED)
    for offset in range(6):
        row = 24 + offset
        base = y - 15 - 29 * offset
        if sheet.cell(row, 1).value is None:
            break
        _box(pdf, right, base, width * 0.46, 28, _INK if not offset else "#F2F5F9")
        if offset and sheet.cell(row, 2).value is None:
            _text(pdf, right + 10, base - 17, sheet.cell(row, 1).value)
            break
        for col in range(1, 5):
            _text(pdf, right + (col - 0.5) * width * 0.46 / 4, base - 17,
                  _display(sheet.cell(row, col)), 9, _INK if offset else "#FFFFFF", centered=True)
    pdf.showPage()


def _table(pdf, sheet, columns, suffix=""):
    weights = [sheet.column_dimensions[sheet.cell(5, col).column_letter].width for col in columns]
    # Allow room for dates and wrapped long answers, independent of printer fonts.
    total = sum(weights)
    inner, top = _start_page(pdf, sheet, suffix)
    widths = [inner * weight / total for weight in weights]

    def draw_row(y, cells, lines, height, header=False):
        x = _MARGIN
        for cell, width, parts in zip(cells, widths, lines, strict=True):
            fill = _INK if header else ("#F0F4F9" if cell.row % 2 == 0 else "#FAFBFD")
            if not header and cell.fill.fill_type == "solid":
                fill = "#" + cell.fill.fgColor.rgb[-6:]
            _box(pdf, x, y, width - 0.5, height - 0.5, fill)
            baseline = y - (height - 11 * len(parts)) / 2 - 8
            for part in parts:
                _text(pdf, x + width / 2, baseline, part, 8.5,
                      "#FFFFFF" if header else _INK, centered=True, bold=header)
                baseline -= 11
            x += width
        return y - height

    def prepare(row, header=False):
        cells = [sheet.cell(row, col) for col in columns]
        lines = [_lines(_display(cell), width - 6, 8.5, _BOLD if header else _REGULAR)
                 for cell, width in zip(cells, widths, strict=True)]
        return cells, lines, max(map(len, lines))

    headers, labels, n = prepare(5, True)
    header_height = max(25, n * 11 + 10)
    y = draw_row(top, headers, labels, header_height, True)
    if sheet.max_row == 5 or isinstance(sheet["B6"], MergedCell):
        _text(pdf, _MARGIN, y - 22, sheet["A6"].value or "집계할 문항별 채점 기록이 없습니다.", color=_MUTED)
    else:
        for row in range(6, sheet.max_row + 1):
            cells, lines, count = prepare(row)
            start = 0
            while start < count:
                if y - (count - start) * 11 - 10 < 36 and y < top - header_height:
                    pdf.showPage()
                    _, top = _start_page(pdf, sheet, suffix)
                    y = draw_row(top, headers, labels, header_height, True)
                capacity = int((y - 46) / 11)
                if capacity < 1:
                    raise ExamResultWorkbookError("제목과 열 이름이 너무 길어 표를 인쇄할 수 없습니다.")
                end = min(count, start + capacity)
                parts = [values[start:end] for values in lines]
                if start and sheet.title in ("학생별 등수", "학생별 답안"):
                    for col in range(3):
                        if not parts[col]:
                            parts[col] = lines[col][:end - start]
                y = draw_row(y, cells, parts, (end - start) * 11 + 10)
                start = end
    pdf.showPage()


def render_analysis_pdf(workbook, selected: list[str]) -> bytes:
    fonts = Path(__file__).resolve().parents[2] / "assets/omr/renderer/fonts"
    for name, weight in ((_REGULAR, "Regular"), (_BOLD, "Bold")):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, str(fonts / f"NotoSansKR-{weight}.ttf")))
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=landscape(A4), pageCompression=1)
    pdf.setTitle(workbook.properties.title)
    for name in selected:
        sheet = workbook[name]
        if name == "시험 요약":
            _summary(pdf, sheet)
        elif name == "학생별 답안" and sheet.max_column > 7 + _ANSWER_GROUP:
            for first in range(8, sheet.max_column + 1, _ANSWER_GROUP):
                last = min(first + _ANSWER_GROUP - 1, sheet.max_column)
                _table(pdf, sheet, [*range(1, 8), *range(first, last + 1)],
                       f"    /    문항 순서 {first - 7}–{last - 7}")
        else:
            _table(pdf, sheet, list(range(1, sheet.max_column + 1)))
    pdf.save()
    return stream.getvalue()
