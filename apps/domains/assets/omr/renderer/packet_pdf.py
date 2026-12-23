"""Build one uniquely marked front and its free-response continuation pages per copy."""

import io

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas

from . import pdf_renderer as pdf


def _marker(c, ticket):
    _, _, family, number, _ = ticket.split(":")
    c.saveState()
    c.setFillColorRGB(1, 1, 1)
    c.rect(pdf._mm(11), pdf._y(47), pdf._mm(60), pdf._mm(28), fill=1, stroke=0)
    size = pdf._mm(26)
    qr = QrCodeWidget(ticket, barWidth=size, barHeight=size, barLevel="M", barBorder=4)
    shape = Drawing(size, size)
    shape.add(qr)
    renderPDF.draw(shape, c, pdf._mm(12), pdf._y(46))
    c.setFillColor(pdf.CT)
    c.setFont(pdf._FB, 10)
    c.drawString(pdf._mm(39), pdf._y(28), f"{number[0]} / {number[1]}쪽")
    c.setFont(pdf._FN, 7)
    c.drawString(pdf._mm(39), pdf._y(34), "묶음 " + family)
    c.drawString(pdf._mm(39), pdf._y(39), "같은 번호끼리 제출")
    c.restoreState()


def _continuation(c, doc):
    c.setFillColor(pdf._brand(doc))
    c.rect(pdf._mm(10), pdf._y(11), pdf._mm(277), pdf._mm(2), fill=1, stroke=0)
    c.setFont(pdf._FB, 12)
    lines = pdf._wrap_text(c, doc.exam_title, pdf._FB, 12, pdf._mm(152), 2)
    for i, line in enumerate(lines):
        c.drawString(pdf._mm(78), pdf._y(21 + 5 * i), line)
    c.setFillColor(pdf.CT)
    c.setFont(pdf._FB, 10)
    c.drawString(pdf._mm(78), pdf._y(34), "서술형 추가 답안")
    c.drawString(pdf._mm(234), pdf._y(34), "성명")
    c.setFont(pdf._FN, 9)
    c.drawString(pdf._mm(78), pdf._y(41), "답안 앞에 문항 번호를 쓰고, 첫 쪽과 묶음 번호가 같은지 확인하세요.")
    c.setStrokeColor(pdf.C1)
    c.line(pdf._mm(243), pdf._y(35), pdf._mm(286), pdf._y(35))
    c.setLineWidth(0.5)
    c.rect(pdf._mm(10), pdf._y(200), pdf._mm(277), pdf._mm(150))
    c.setStrokeColor(pdf.C_RULE_SOFT)
    for y in range(60, 200, 10):
        c.line(pdf._mm(10), pdf._y(y), pdf._mm(287), pdf._y(y))


def render_packets(doc, packets):
    pdf._register_fonts()
    output = io.BytesIO()
    c = canvas.Canvas(output, pagesize=landscape(A4))
    c.setTitle(f"{doc.exam_title} OMR")
    renderer = pdf.OMRPdfRenderer()
    for pages in packets:
        for index, ticket in enumerate(pages):
            if index == 0:
                renderer.draw_sheet(c, doc, packet=True)
            else:
                _continuation(c, doc)
            _marker(c, ticket)
            c.showPage()
    c.save()
    return output.getvalue()
