"""Render a one-question master for each selected mistake in the Tools worker."""

import hashlib
import io
import math
from contextlib import ExitStack

from apps.support.results.wrong_note_pdf_background import merge_background, open_background
from apps.domains.results.services import wrong_note_pdf_service as pdf
from apps.domains.results.services.wrong_note_document_options import light_background

MAX_SOURCE = 4 * 1024 * 1024
INVALID_AREA = "문제 영역을 포함해 각 항목의 위치와 크기를 용지 안에 지정해 주세요."
DEFAULT_PROMPT = "틀린 이유와 다시 푼 과정을 적어 보세요."


def _boxes(settings):
    from apps.domains.results.services.wrong_note_native_form import FIELDS

    boxes = settings.get("boxes")
    if not isinstance(boxes, dict) or "문제" not in boxes or boxes.keys() - FIELDS:
        raise ValueError(INVALID_AREA)
    for rect in boxes.values():
        if (not isinstance(rect, list) or len(rect) != 4 or
                not all(type(v) in (int, float) and 0 <= v <= 1 and math.isfinite(v) for v in rect)):
            raise ValueError(INVALID_AREA)
        x, y, w, h = rect
        if w < 0.02 or h < 0.01 or x + w > 1.000001 or y + h > 1.000001:
            raise ValueError(INVALID_AREA)
    return boxes


def validate_source(kind, raw, settings):
    if not raw or len(raw) > MAX_SOURCE:
        raise ValueError("4MB 이하의 빈 양식 파일을 선택하세요.")
    if kind == "hwpx":
        from apps.domains.results.services.wrong_note_native_form import validate_hwpx

        boxes = _boxes(settings) if "boxes" in settings else None
        try:
            return validate_hwpx(raw, boxes)
        except ValueError as exc:
            if str(exc).startswith(("편집 가능한", "지원하지 않는", "외부")):
                raise
        except Exception:
            pass
        raise ValueError("한글 양식을 읽을 수 없습니다. 한 쪽짜리 HWPX로 다시 저장하거나 예제를 사용하세요.")
    if kind == "pdf":
        with open_background(raw):
            return {"boxes": _boxes(settings)}
    raise ValueError("HWPX 또는 PDF 파일을 선택하세요. HWP는 편집 화면에서 변환 후 저장하세요.")


def _pages(tenant, enrollment, options, rows, need_solution, deadline):
    for i, item in enumerate(rows, 1):
        pdf._remaining_seconds(deadline)
        visuals = {}
        for field, loader in (("문제", pdf._load_question_image), ("해설", pdf._load_explanation_image)):
            if field == "해설" and not need_solution:
                continue
            image = loader(item, deadline_monotonic=deadline)
            if image is not None:
                try:
                    visuals[field] = pdf._hwpx_visual(image)
                finally:
                    image.close()
        yield {
            "학생명": str(enrollment.student.name or "학생"),
            "학원명": str(tenant.name or "학원"),
            "제목": options.get("title", "오답노트"),
            "차시": pdf._session_label(item),
            "시험명": str(item.get("exam_title") or "시험"),
            "문항번호": pdf._display_question_label(item, i),
            "풀이안내": options.get("prompt", DEFAULT_PROMPT),
            "순번": f"{i:02d}",
            "총문항": f"{len(rows):02d}",
            "정답": str(item.get("correct_answer") or "미등록"),
            "해설": str((item.get("extra") or {}).get("explanation_text") or ""),
            "문제": "등록된 문제 이미지가 없습니다.",
        }, visuals


def _layer(canvas, field, box, values, visuals, font, size=12):
    """Place without stretching. All coordinates are points measured from the lower left."""
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.utils import simpleSplit

    x, y, w, h = box
    image = visuals.get(field)
    if image:
        canvas.drawImage(ImageReader(io.BytesIO(image["data"])), x, y, w, h,
                         preserveAspectRatio=True, anchor="c", mask="auto")
    elif values[field]:
        text = values[field]
        size = min(size, h * 0.8)
        while size > 5:
            lines = simpleSplit(text, font, size, w)
            if (len(lines) * size * 1.2 <= h
                    and all(canvas.stringWidth(line, font, size) <= w for line in lines)):
                break
            size -= 0.5
        else:
            # CJK words need not contain whitespace.
            chars = max(1, int(w / (size * 1.1)))
            lines = [text[j:j+chars] for j in range(0, len(text), chars)]
            if len(lines) * size * 1.2 > h:
                raise ValueError(f"{field} 내용이 길어 칸에 들어가지 않습니다. 영역을 넓히거나 기본 양식을 선택하세요.")
        canvas.setFont(font, size)
        for j, line in enumerate(lines):
            canvas.drawString(x, y + h / 2 + (len(lines) / 2 - j - 0.8) * size * 1.2, line)


def _journal(canvas, values, visuals, options, regular, bold):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.units import mm

    ink = HexColor("#1A293B")
    muted = HexColor("#546579")
    accent = HexColor(options.get("accent", "#1D3957"))
    mark = ink if light_background(options.get("accent", "#1D3957")) else accent
    canvas.setFillColor(mark)
    canvas.setFont(bold, 10)
    canvas.drawString(46, 788, values["학원명"])
    canvas.drawRightString(549, 788, f"REVIEW     {values['순번']}    /    {values['총문항']}")
    canvas.setFillColor(accent)
    canvas.rect(46, 773, 503, 2.4, fill=1, stroke=0)
    canvas.setFillColor(ink)
    _layer(canvas, "제목", (46, 715, 382, 51), values, visuals, bold, 23)
    _layer(canvas, "학생명", (448, 715, 101, 47), values, visuals, bold, 13)
    canvas.setFillColor(HexColor("#EFF3F7"))
    canvas.roundRect(46, 676, 503, 32, 5, fill=1, stroke=0)
    canvas.setFillColor(mark)
    _layer(canvas, "문항번호", (59, 676, 88, 32), values, visuals, bold, 12)
    canvas.setFillColor(muted)
    _layer(canvas, "차시", (157, 676, 120, 32), values, visuals, regular, 10)
    _layer(canvas, "시험명", (289, 676, 246, 32), values, visuals, regular, 10)
    memo = options.get("writing_space_mm", 32) * mm
    has_tip = visuals.get("해설") or values["해설"]
    check = 172 if has_tip else 68
    start = check + 36
    _layer(canvas, "문제", (46, start + memo + 36, 503, 623 - start - memo), values, visuals, regular)
    canvas.setFillColor(mark)
    canvas.setFont(bold, 10)
    canvas.drawString(46, start + memo + 10, "RETRY")
    _layer(canvas, "풀이안내", (104, start + memo, 444, 28), values, visuals, regular, 10)
    canvas.setStrokeColor(HexColor("#D4DCE5"))
    canvas.setLineWidth(0.55)
    for y in range(0, int(memo), 21):
        canvas.line(46, start + y, 549, start + y)
    canvas.setFillColor(mark)
    canvas.setFont(bold, 10)
    canvas.drawString(46, check, "CHECK")
    canvas.drawString(104, check, "정답")
    _layer(canvas, "정답", (136, check - 8, 410, 25), values, visuals, bold, 11)
    canvas.setFillColor(muted)
    if has_tip:
        _layer(canvas, "해설", (46, 48, 503, 106), values, visuals, regular, 10)


def _pdf_form(raw, settings, options, pages):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    regular, bold = pdf._ensure_korean_font()
    with ExitStack() as stack:
        source = stack.enter_context(open_background(raw)) if raw else None
        width, height = (source[0].rect.width, source[0].rect.height) if source else A4
        buffer = io.BytesIO()
        overlay = canvas.Canvas(buffer, pagesize=(width, height), pageCompression=1)
        for values, visuals in pages:
            if source:
                for field, (x, y, w, h) in _boxes(settings).items():
                    rect = (x*width, (1-y-h)*height, w*width, h*height)
                    _layer(overlay, field, rect, values, visuals, regular)
            else:
                _journal(overlay, values, visuals, options, regular, bold)
            overlay.showPage()
        overlay.save()
        if not source:
            return buffer.getvalue()
        return merge_background(source, buffer.getvalue())


def render_form(*, job, tenant, enrollment, items, options, deadline_monotonic):
    if not items:
        raise pdf.WrongNotePDFEmptyError("모을 오답이 없습니다.")
    raw, settings = None, {}
    if options.get("template_id"):
        from apps.domains.results.models import WrongNoteTemplate
        from apps.infrastructure.storage.r2 import get_object_bytes_r2_storage

        # New requests cannot choose an archived form. A previously authorized retry keeps its source.
        form = WrongNoteTemplate.objects.filter(
            tenant=tenant, pk=options["template_id"], kind=job.output_format,
        ).first()
        if not form:
            raise ValueError("양식을 찾지 못했습니다. 학원 양식을 다시 선택하세요.")
        raw = get_object_bytes_r2_storage(key=form.file_key, max_bytes=MAX_SOURCE, timeout_seconds=10)
        if not raw or hashlib.sha256(raw).hexdigest() != form.file_sha256:
            raise ValueError("저장된 원본을 확인할 수 없습니다. 양식을 다시 등록하세요.")
        settings = form.settings
    need_solution = not raw or "해설" in settings.get("fields", settings.get("boxes", {}))
    pages = _pages(tenant, enrollment, options, pdf._sorted_items(items), need_solution, deadline_monotonic)
    if job.output_format == "hwpx":
        from apps.domains.results.services.wrong_note_native_form import fill_hwpx, sample_hwpx

        master = raw or sample_hwpx(options.get("accent", "#1D3957"), options.get("writing_space_mm", 32))
        boxes = _boxes(settings) if "boxes" in settings else None
        return fill_hwpx(master, pages, lambda: pdf._remaining_seconds(deadline_monotonic), boxes=boxes)
    return _pdf_form(raw, settings, options, pages)
