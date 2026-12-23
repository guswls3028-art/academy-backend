# apps/domains/assets/omr/renderer/pdf_renderer.py
"""
OMR PDF 렌더러 v15 — reportlab 기반 벡터 PDF 생성 (브랜드형 한국 표준 OMR 스타일)

좌표계: meta_generator.py (좌상단 mm) → reportlab (좌하단 pt)

═══════════════════════════════════════════════════
시각 시스템 정의 v15.3
═══════════════════════════════════════════════════

A. STROKE & COLOR
  S1  2.00pt  #000000  외곽 + 컬럼 구분 (통합 프레임)
  S2  0.80pt  #333333  헤더↔본문 구분선
  S3  0.50pt  #777777  5행 강조 가로선
  S4  0.20pt  #cccccc  일반 행 구분 — 미세
  S5  0.30pt  #444444  버블 외곽

B. SPACING (mm)
  로고 영역 상단 패딩     5
  로고 → 시험명           3
  시험명 → 부제           2
  카드 헤더 높이          5.5
  좌패널 ↔ 우답안         3 (LP_GAP)

C. TEXT HIERARCHY
  시험명      Bold  12pt  #000000
  부제        Reg    7pt  #666666
  섹션 헤더   Bold  5.5pt #222222
  문항번호    Bold   8pt  #000000
  버블 숫자   Bold  6.5pt #888888
  안내 제목   Bold  6.5pt #222222
  안내 본문   Reg   5.5pt #666666

D. 통합 프레임 구조 (v14)
  좌측 패널  단일 rect + 내부 구분선
  답안 영역  단일 외곽 rect + 세로선 칸막이 (독립 박스 없음)
  그리기 순서: 배경 fill → 내부선 → 외곽 stroke → 텍스트 → 버블

E. 인식 시스템 v15.2 (원칙: 모든 인식마크는 AI 엔진이 실제로 사용하는 것만)
  코너 마커    4mm 얇은 브래킷 3개 + BL 삼각형
               오프셋 3mm, 팔 두께 1mm, 순흑 #000 — homography 전역 정렬
  컬럼 앵커    각 답안 컬럼 TL/BR 2mm 사각형 — 컬럼별 local affine 잔차 보정
               (종이 비선형 왜곡/ADF 늘어짐 대응)
  식별번호 앵커 학생번호 그리드 TL/BR 2mm 사각형 — identifier 영역 local affine
  장식 마크 없음 — engine이 사용하지 않는 인식마크는 그리지 않음
═══════════════════════════════════════════════════
"""
from __future__ import annotations

import io
import os
import platform
import re

from reportlab.lib.units import mm as MM
from reportlab.lib.pagesizes import landscape, A4
from reportlab.lib.colors import black, white, HexColor
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader

from apps.domains.assets.omr.dto.omr_document import OMRDocument
from apps.domains.assets.omr.services.meta_generator import (
    PAGE_W, PAGE_H,
    CONTENT_X, CONTENT_Y, CONTENT_H,
    LP_W, LP_BORDER, LP_PAD_X,
    ANS_X,
    MC_COL_W, MC_COL_GAP, MC_HEADER_H, MC_NUM_W, MC_BUB_PAD,
    BUB_W, BUB_H,
    ESSAY_GRID_WIDTH,
    ID_DIGITS, ID_VALUES, ID_BUB_GAP, ID_BUB_H, ID_BUB_W,
    ID_DIGIT_W, ID_SEP_W,
    MARGIN_R,
    # v15 인식 마크 SSOT 상수
    MARKER_OFF, MARKER_SZ, MARKER_TH,
    COL_ANCHOR_SZ, COL_ANCHOR_OUTSET,
    # 좌측 패널 수직 분할 + 식별번호 내부 구조 SSOT
    LP_H_NOTE, LP_H_PHONE, LP_H_NAME,
    ID_HEADER_H, ID_WRITE_TOP_PAD, ID_WRITE_H, ID_WRITE_BOT_PAD, ID_ANCHOR_SZ,
    build_mc_column_ranges,
)

# ══════════════════════════════════════════════
# A. STROKE & COLOR (v14 — 통합 프레임 + 한국 표준)
# ══════════════════════════════════════════════
# 디자인: v8 깔끔함 + v14 구조 (통합 프레임, 타이밍, ①②③④⑤)
# 핵심: 가늘고 연한 선. 버블만 또렷. 나머지 전부 뒤로.
S1 = 0.80   # 외곽 — v8 원본값. 가늘고 깔끔
S2 = 0.50   # 헤더 구분
S3 = 0.35   # 5행 강조 — 은은
S4 = 0.25   # 일반 행 — 최소 인쇄 보장
S5 = 0.35   # 버블 외곽

# ── v8 톤: 순검정 없음. 전체 부드러운 회색 ──
C1 = HexColor("#333333")      # 외곽 — 회색 (순검정 아님)
C2 = HexColor("#555555")      # 헤더/컬럼 구분
C3 = HexColor("#aaaaaa")      # 5행
C4 = HexColor("#cccccc")      # 일반 행
C5 = HexColor("#444444")      # 버블 외곽

# C. TEXT HIERARCHY
CT  = HexColor("#111111")      # 번호
CT2 = HexColor("#222222")      # 헤더 라벨
CT3 = HexColor("#666666")      # 부제/안내본문
CT4 = HexColor("#999999")      # 버블숫자 — 인쇄 시 보이되 마킹하면 덮임

# 배경 — 극도로 은은
C_HDR = HexColor("#f4f4f4")         # MC 헤더
C_HDR_ESSAY = HexColor("#f4f4f4")   # 서술형 헤더 — 동일 톤
C_ZEBRA = HexColor("#fafafa")       # zebra
C_BUB_FILL = HexColor("#f8f8f8")    # 버블 내부 — 미세 회색 (순백보다 부드러움)
C_G10 = HexColor("#666666")         # 10행
C_PANEL_BG = HexColor("#fdfdfd")    # 좌측 패널 바탕
C_RULE_SOFT = HexColor("#e6e8eb")   # 안내/메타 보조선

DEFAULT_BRAND_HEX = "#2563eb"

# 번호 칼럼 배경
C_NUM_BG = white                    # 깔끔

# B. SPACING (mm)
PAD_LOGO_TOP = 5.0
GAP_LOGO_TITLE = 3.0
GAP_TITLE_SUB = 2.0
HEADER_H = 5.5

# E. BALANCE (mm, 위→아래) — meta_generator SSOT 공유
H_NOTE = LP_H_NOTE
H_PHONE = LP_H_PHONE
H_NAME = LP_H_NAME
H_LOGO = CONTENT_H - H_NOTE - H_PHONE - H_NAME

# 폰트
_FONT_OK = False
_FN = "OMRFont"
_FB = "OMRFontBold"


def _mm(v: float) -> float:
    return v * MM

def _y(y_mm: float) -> float:
    return _mm(PAGE_H) - _mm(y_mm)


def _normalize_hex_color(value: str | None) -> str:
    if not isinstance(value, str):
        return DEFAULT_BRAND_HEX
    raw = value.strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", raw):
        return raw
    if re.fullmatch(r"#[0-9a-fA-F]{3}", raw):
        return "#" + "".join(ch * 2 for ch in raw[1:])
    return DEFAULT_BRAND_HEX


def _mix_hex(a: str, b: str, b_ratio: float) -> str:
    a = _normalize_hex_color(a)
    b = _normalize_hex_color(b)
    b_ratio = max(0.0, min(1.0, b_ratio))
    a_ratio = 1.0 - b_ratio
    ar, ag, ab = (int(a[i:i + 2], 16) for i in (1, 3, 5))
    br, bg, bb = (int(b[i:i + 2], 16) for i in (1, 3, 5))
    return f"#{round(ar * a_ratio + br * b_ratio):02x}{round(ag * a_ratio + bg * b_ratio):02x}{round(ab * a_ratio + bb * b_ratio):02x}"


def _brand(doc: OMRDocument):
    return HexColor(_normalize_hex_color(doc.brand_color))


def _brand_tint(doc: OMRDocument, white_ratio: float = 0.92):
    return HexColor(_mix_hex(_normalize_hex_color(doc.brand_color), "#ffffff", white_ratio))


def _wrap_text(c, text: str, font_name: str, font_size: float, max_width: float, max_lines: int) -> list[str]:
    text = (text or "").strip()
    if not text:
        return [""]

    def fits(s: str) -> bool:
        return c.stringWidth(s, font_name, font_size) <= max_width

    tokens = text.split()
    if len(tokens) <= 1:
        tokens = list(text)

    lines: list[str] = []
    current = ""
    truncated = False
    for token in tokens:
        joiner = "" if len(tokens) == len(text) else " "
        candidate = token if not current else f"{current}{joiner}{token}"
        if fits(candidate):
            current = candidate
            continue
        if current:
            lines.append(current)
            current = token
        else:
            lines.append(token)
            current = ""
        if len(lines) >= max_lines:
            truncated = True
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    elif current:
        truncated = True

    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    if truncated and len(lines) == max_lines:
        last = lines[-1]
        while last and not fits(last + "..."):
            last = last[:-1]
        lines[-1] = last + "..."
    return lines or [text[:1]]


def _register_fonts():
    global _FONT_OK
    if _FONT_OK:
        return
    reg, bold = [], []
    if platform.system() == "Windows":
        fd = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        reg = [os.path.join(fd, "malgun.ttf"), os.path.join(fd, "NotoSansKR-VF.ttf")]
        bold = [os.path.join(fd, "malgunbd.ttf")]
    else:
        # Linux — .ttf 우선 (.ttc는 subfontIndex 필요)
        reg = ["/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
               "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf"]
        bold = ["/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
                "/usr/share/fonts/truetype/noto/NotoSansKR-Bold.ttf"]
    bd = os.path.join(os.path.dirname(__file__), "fonts")
    reg.append(os.path.join(bd, "NotoSansKR-Regular.ttf"))
    bold.append(os.path.join(bd, "NotoSansKR-Bold.ttf"))

    # .ttc fallback (subfontIndex=0 for Korean)
    ttc_reg = ["/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]
    ttc_bold = ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]

    # Regular
    reg_ok = False
    for p in reg:
        if os.path.isfile(p):
            try:
                pdfmetrics.registerFont(TTFont(_FN, p))
                reg_ok = True
                break
            except Exception:
                continue
    if not reg_ok:
        for p in ttc_reg:
            if os.path.isfile(p):
                try:
                    pdfmetrics.registerFont(TTFont(_FN, p, subfontIndex=0))
                    reg_ok = True
                    break
                except Exception:
                    continue

    # Bold
    bold_ok = False
    for p in bold:
        if os.path.isfile(p):
            try:
                pdfmetrics.registerFont(TTFont(_FB, p))
                bold_ok = True
                break
            except Exception:
                continue
    if not bold_ok:
        for p in ttc_bold:
            if os.path.isfile(p):
                try:
                    pdfmetrics.registerFont(TTFont(_FB, p, subfontIndex=0))
                    bold_ok = True
                    break
                except Exception:
                    continue
    # 최후 fallback: Regular 폰트 파일을 Bold 이름으로도 등록
    if not bold_ok:
        for p in (reg + ttc_reg):
            if os.path.isfile(p):
                try:
                    if p.endswith(".ttc"):
                        pdfmetrics.registerFont(TTFont(_FB, p, subfontIndex=0))
                    else:
                        pdfmetrics.registerFont(TTFont(_FB, p))
                    break
                except Exception:
                    continue
    _FONT_OK = True


# ══════════════════════════════════════════════
# 공통 그리기 헬퍼
# ══════════════════════════════════════════════

def _header(c, x_pt, w_pt, top_mm, label, accent=None):
    """S2 구분선 + 배경 + 라벨."""
    c.setFillColor(C_HDR)
    c.rect(x_pt, _y(top_mm + HEADER_H), w_pt, _mm(HEADER_H), fill=1, stroke=0)
    if accent is not None:
        c.setFillColor(accent)
        c.rect(x_pt, _y(top_mm + HEADER_H), _mm(1.2), _mm(HEADER_H), fill=1, stroke=0)
    c.setStrokeColor(C2); c.setLineWidth(S2)
    c.line(x_pt, _y(top_mm + HEADER_H), x_pt + w_pt, _y(top_mm + HEADER_H))
    c.setFont(_FB, 7); c.setFillColor(CT2)
    c.drawCentredString(x_pt + w_pt / 2, _y(top_mm + HEADER_H - 1.5), label)


class OMRPdfRenderer:

    def render(self, doc: OMRDocument) -> bytes:
        _register_fonts()
        buf = io.BytesIO()
        cv = canvas.Canvas(buf, pagesize=landscape(A4))
        cv.setTitle(f"{doc.exam_title} OMR")
        self.draw_sheet(cv, doc)
        cv.save()
        return buf.getvalue()

    def draw_sheet(self, cv, doc: OMRDocument, *, packet=False):
        self._corners(cv)
        self._left(cv, doc, packet=packet)
        self._answer_area(cv, doc)
        self._essay_score_marks(cv, doc)
        self._essay_score_grid(cv, doc)

    # ── v15.2 코너 마커 — 얇은 ㄱ자 브래킷 3개 + BL 삼각형 (min.t 참고) ──
    # meta_generator.MARKER_OFF/SZ/TH SSOT. TL/TR/BR은 bracket, BL은 orientation용 삼각형.
    def _corners(self, c):
        off = MARKER_OFF
        sz = MARKER_SZ
        th = MARKER_TH
        pw, ph = PAGE_W, PAGE_H

        c.setFillColor(black)

        # TL ┐: 귀퉁이 (off, off), 팔 오른쪽+아래로
        # 수평 팔 (위쪽): x=[off..off+sz], y=[off..off+th]
        c.rect(_mm(off), _y(off + th), _mm(sz), _mm(th), fill=1, stroke=0)
        # 수직 팔 (왼쪽): x=[off..off+th], y=[off..off+sz]
        c.rect(_mm(off), _y(off + sz), _mm(th), _mm(sz), fill=1, stroke=0)

        # TR ┌: 귀퉁이 (pw-off, off), 팔 왼쪽+아래로
        c.rect(_mm(pw - off - sz), _y(off + th), _mm(sz), _mm(th), fill=1, stroke=0)
        c.rect(_mm(pw - off - th), _y(off + sz), _mm(th), _mm(sz), fill=1, stroke=0)

        # BL 삼각형 (orientation 판별용 비대칭 신호)
        p = c.beginPath()
        p.moveTo(_mm(off), _y(ph - off))
        p.lineTo(_mm(off + sz), _y(ph - off))
        p.lineTo(_mm(off + sz / 2), _y(ph - off - sz))
        p.close()
        c.drawPath(p, fill=1, stroke=0)

        # BR ┘: 귀퉁이 (pw-off, ph-off), 팔 왼쪽+위로
        c.rect(_mm(pw - off - sz), _y(ph - off), _mm(sz), _mm(th), fill=1, stroke=0)
        c.rect(_mm(pw - off - th), _y(ph - off - th), _mm(th), _mm(sz), fill=1, stroke=0)

    # ══════════════════════════════════════════
    # 좌측 패널
    # ══════════════════════════════════════════
    def _left(self, c, doc: OMRDocument, *, packet=False):
        x = _mm(CONTENT_X)
        w = _mm(LP_W)
        accent = _brand(doc)

        t_logo = CONTENT_Y
        t_name = t_logo + H_LOGO
        t_phone = t_name + H_NAME
        t_note = t_phone + H_PHONE

        c.setFillColor(C_PANEL_BG)
        c.rect(x, _y(CONTENT_Y + CONTENT_H), w, _mm(CONTENT_H), fill=1, stroke=0)
        c.setFillColor(accent)
        c.rect(x, _y(CONTENT_Y + 1.6), w, _mm(1.6), fill=1, stroke=0)

        # 내부 요소 먼저 (fill → line → text)
        # 1) 로고+제목
        self._logo_title(c, doc, x, w, t_logo, H_LOGO, packet=packet)

        # 2) 성명
        _header(c, x, w, t_name, "성 명", accent)
        c.setStrokeColor(C1); c.setLineWidth(S1)
        c.line(x, _y(t_name), x + w, _y(t_name))

        # 3) 전화번호
        _header(c, x, w, t_phone, doc.identifier_text[0], accent)
        c.setStrokeColor(C1); c.setLineWidth(S1)
        c.line(x, _y(t_phone), x + w, _y(t_phone))
        self._phone(c, x, w, t_phone)

        # 4) 안내
        c.setStrokeColor(C1); c.setLineWidth(S1)
        c.line(x, _y(t_note), x + w, _y(t_note))
        self._note(c, doc, x, w, t_note)

        # 외곽 프레임 — 맨 마지막 (fill에 덮이지 않음)
        c.setStrokeColor(C1); c.setLineWidth(S1)
        c.rect(x, _y(CONTENT_Y + CONTENT_H), w, _mm(CONTENT_H), stroke=1, fill=0)

        # 5) QR 예약 영역 (안내 카드 우하단)
        qr_x = x + w - _mm(9)
        qr_y = _y(t_note + H_NOTE - 1)
        c.setStrokeColor(C4); c.setLineWidth(S4)
        c.setDash(1, 1)
        c.rect(qr_x, qr_y, _mm(8), _mm(8), stroke=1, fill=0)
        c.setDash()

    def _logo_title(self, c, doc, x, w, top, h, *, packet=False):
        """로고 + 시험명 + 부제. 로고는 항상 존재."""
        ix = x + _mm(LP_PAD_X)
        iw = w - 2 * _mm(LP_PAD_X)
        cx = x + w / 2  # 중심축
        accent = _brand(doc)

        c.setFont(_FB, 5.2); c.setFillColor(accent)
        c.drawCentredString(cx, _y(top + 6.1), "OMR ANSWER SHEET")
        c.setStrokeColor(C_RULE_SOFT); c.setLineWidth(S4)
        c.line(ix + _mm(4), _y(top + 8.2), ix + iw - _mm(4), _y(top + 8.2))

        # 로고 — 영역의 38% 이내, 상단 브랜드 헤더 아래 배치
        logo_ceil = _y(top + 12.0)
        logo_max = _mm(min(h * 0.38, 24))
        cursor = logo_ceil

        if packet:
            cursor = _y(top + 43)
        elif doc.logo_variant == "movementhui-print":
            cursor = self._movementhui_print_logo(c, cx, logo_ceil) - _mm(GAP_LOGO_TITLE)
        elif doc.logo_bytes:
            try:
                img = ImageReader(io.BytesIO(doc.logo_bytes))
                ow, oh = img.getSize()
                sc = min(iw * 0.85 / ow, logo_max / oh)
                dw, dh = ow * sc, oh * sc
                img_x = ix + (iw - dw) / 2
                img_y = logo_ceil - dh
                c.drawImage(img, img_x, img_y, dw, dh,
                            preserveAspectRatio=True, mask="auto")
                cursor = img_y - _mm(GAP_LOGO_TITLE)
            except Exception:
                cursor = logo_ceil - _mm(8)

        # 시험명
        title_len = len(doc.exam_title) if doc.exam_title else 0
        title_pt = 8.5 if title_len > 28 else (9.5 if title_len > 18 else 11.5)
        c.setFont(_FB, title_pt); c.setFillColor(CT)
        title_lines = _wrap_text(c, doc.exam_title, _FB, title_pt, iw * 0.94, 2)
        for idx, line in enumerate(title_lines):
            c.drawCentredString(cx, cursor - idx * (title_pt + 1.2), line)

        # 부제
        parts = []
        if doc.lecture_name: parts.append(doc.lecture_name)
        if doc.session_name: parts.append(doc.session_name)
        if parts:
            c.setFont(_FN, 7); c.setFillColor(CT3)
            sub_y = cursor - len(title_lines) * (title_pt + 1.2) - _mm(1.5)
            c.drawCentredString(cx, sub_y, " / ".join(parts))

    @staticmethod
    def _movementhui_print_logo(c, cx, top_y):
        """흰 답안지에 맞춘 이동휘 기본 로고. 원본 남색 사각 배경은 그리지 않는다."""
        navy = HexColor("#1a253b")
        gold = HexColor("#9b7200")
        cy = top_y - _mm(7.8)
        c.saveState()
        c.setStrokeColor(gold)
        c.setLineWidth(_mm(0.48))
        for angle in (0, 60, 120):
            c.saveState()
            c.translate(cx, cy)
            c.rotate(angle)
            c.ellipse(-_mm(7.2), -_mm(2.7), _mm(7.2), _mm(2.7), stroke=1, fill=0)
            c.restoreState()
        c.setFillColor(navy)
        c.circle(cx, cy, _mm(1.35), stroke=0, fill=1)
        c.setFillColor(gold)
        for dx, dy in ((-7.2, 0), (3.6, 6.3), (3.6, -6.3)):
            c.circle(cx + _mm(dx), cy + _mm(dy), _mm(0.68), stroke=0, fill=1)
        c.setFillColor(navy)
        c.setFont(_FB, 13.2)
        c.drawCentredString(cx, top_y - _mm(19.5), "동휘원소")
        c.setFillColor(HexColor("#5c4827"))
        c.setFont(_FB, 5.5)
        c.drawCentredString(cx, top_y - _mm(22.5), "과학연구소")
        c.restoreState()
        return top_y - _mm(24)

    def _phone(self, c, x, w, top):
        """전화번호 쓰기 칸 + 버블 그리드 — 동일 칼럼 그리드 사용."""
        inner_x = x + _mm(LP_BORDER + LP_PAD_X)
        inner_w = LP_W - 2 * LP_BORDER - 2 * LP_PAD_X

        # ── 통일 칼럼 그리드 (쓰기칸 = 버블그리드 동일 폭) ──
        dw = ID_DIGIT_W              # 5.8mm — meta_generator SSOT
        sw = ID_SEP_W                # 3.5mm — 대시 구분자
        gw = ID_DIGITS * dw + sw
        gx = inner_x + _mm((inner_w - gw) / 2)

        wy = top + HEADER_H + 2.0    # 쓰기 칸 y
        ch = 7.0                      # 쓰기 칸 높이

        # 쓰기 칸 — 버블 칼럼과 정확히 같은 x 사용
        c.setLineWidth(S4 + 0.15); c.setStrokeColor(C2)
        for d in range(ID_DIGITS):
            col_x_mm = (d * dw) if d < 4 else (4 * dw + sw + (d - 4) * dw)
            dx = gx + _mm(col_x_mm)
            c.rect(dx, _y(wy + ch), _mm(dw), _mm(ch), stroke=1, fill=0)

        # 대시
        if ID_DIGITS > 4:
            sx = gx + _mm(4 * dw)
            c.setFont(_FB, 10); c.setFillColor(CT)
            c.drawCentredString(sx + _mm(sw / 2), _y(wy + ch - 1.5), "–")

        # 버블 그리드 — ID 전용 크기 사용 (meta_generator SSOT와 일치)
        # by0 = top + ID_HEADER_H + ID_WRITE_TOP_PAD + ID_WRITE_H + ID_WRITE_BOT_PAD
        by0 = top + ID_HEADER_H + ID_WRITE_TOP_PAD + ID_WRITE_H + ID_WRITE_BOT_PAD
        bg = ID_BUB_GAP
        c.setLineWidth(S5)
        for d in range(ID_DIGITS):
            col_x_mm = (d * dw) if d < 4 else (4 * dw + sw + (d - 4) * dw)
            dx = gx + _mm(col_x_mm)
            ccx = dx + _mm(dw / 2)
            for v in range(ID_VALUES):
                by = by0 + v * (ID_BUB_H + bg)
                bcy = _y(by + ID_BUB_H / 2)
                c.setStrokeColor(C5); c.setFillColor(C_BUB_FILL)
                c.ellipse(ccx - _mm(ID_BUB_W/2), bcy - _mm(ID_BUB_H/2),
                          ccx + _mm(ID_BUB_W/2), bcy + _mm(ID_BUB_H/2), stroke=1, fill=1)
                c.setFont(_FN, 5.5); c.setFillColor(CT4)
                c.drawCentredString(ccx, bcy - _mm(0.8), str(v))

        # ── identifier 로컬 앵커 (engine._detect_id_anchors가 사용) ──
        # meta_generator._build_identifier_meta와 같은 좌표. 2mm × 2mm 순흑 정사각형.
        grid_start_x_mm = CONTENT_X + LP_BORDER + LP_PAD_X + 2.5 + (LP_W - 2*LP_BORDER - 2*LP_PAD_X - 2*2.5 - (ID_DIGITS*ID_DIGIT_W + ID_SEP_W)) / 2
        grid_end_x_mm = grid_start_x_mm + ID_DIGITS * ID_DIGIT_W + ID_SEP_W
        grid_end_y_mm = by0 + (ID_VALUES - 1) * (ID_BUB_H + bg) + ID_BUB_H
        a_half = ID_ANCHOR_SZ / 2
        a_tl_cx = grid_start_x_mm - a_half - 0.5
        a_tl_cy = by0 - a_half - 0.5
        a_br_cx = grid_end_x_mm + a_half + 0.5
        a_br_cy = grid_end_y_mm + a_half + 0.5
        c.setFillColor(black)
        c.rect(_mm(a_tl_cx - a_half), _y(a_tl_cy + a_half),
               _mm(ID_ANCHOR_SZ), _mm(ID_ANCHOR_SZ), fill=1, stroke=0)
        c.rect(_mm(a_br_cx - a_half), _y(a_br_cy + a_half),
               _mm(ID_ANCHOR_SZ), _mm(ID_ANCHOR_SZ), fill=1, stroke=0)

    def _note(self, c, doc: OMRDocument, x, w, top):
        """답안지 작성 안내 — 일관된 들여쓰기."""
        pad = 3.0                     # 좌측 패딩 mm
        ix = x + _mm(pad)             # 텍스트 시작 x
        nix = ix + _mm(2.5)           # 번호 뒤 들여쓰기 (2번째 줄)
        lh = 3.8                      # 줄 간격 mm

        ty = _y(top + 3.5)

        c.setFont(_FB, 6.5); c.setFillColor(CT2)
        c.drawString(ix, ty, "답안지 작성 안내")
        if doc.print_note:
            c.setFont(_FN, 5.5)
            c.drawRightString(x + w - _mm(pad), ty, doc.print_note)

        y0 = ty - _mm(4.5)
        line = 0

        def _line_y(n):
            return y0 - _mm(lh * n)

        # 1. 전화번호
        c.setFont(_FN, 5.5); c.setFillColor(CT3)
        c.drawString(ix, _line_y(line), "1. " + doc.identifier_text[1])
        line += 1
        c.drawString(nix, _line_y(line), doc.identifier_text[2])
        line += 1
        instruction_number = 2

        if doc.mc_count > 0:
            y = _line_y(line)
            prefix = f"{instruction_number}. 객관식은 "
            c.drawString(ix, y, prefix)
            x2 = ix + c.stringWidth(prefix, _FN, 5.5)
            c.setFont(_FB, 5.5)
            c.drawString(x2, y, "컴퓨터용 사인펜")
            x3 = x2 + c.stringWidth("컴퓨터용 사인펜", _FB, 5.5)
            c.setFont(_FN, 5.5)
            c.drawString(x3, y, "으로 칠해주세요.")
            line += 1
            instruction_number += 1

        if doc.render_essay_count > 0:
            instruction = doc.essay_instruction
            c.drawString(ix, _line_y(line), f"{instruction_number}. {instruction}")
            line += 1
            instruction_number += 1

        y = _line_y(line)
        prefix = f"{instruction_number}. "
        c.drawString(ix, y, prefix)
        x2 = ix + c.stringWidth(prefix, _FN, 5.5)
        c.setFont(_FB, 5.5)
        c.drawString(x2, y, "수정테이프")
        x3 = x2 + c.stringWidth("수정테이프", _FB, 5.5)
        c.setFont(_FN, 5.5)
        c.drawString(x3, y, "를 사용해주세요. (수정액 금지)")
        line += 1
        instruction_number += 1

        if doc.mc_count <= 0:
            return

        c.drawString(ix, _line_y(line), f"{instruction_number}. 올바른 마킹:  ")
        mark_x = ix + _mm(17)
        mark_y = _line_y(line) + _mm(0.5)
        c.setFillColor(HexColor("#333333"))
        c.ellipse(mark_x, mark_y - _mm(1.3), mark_x + _mm(2.8), mark_y + _mm(1.3),
                  fill=1, stroke=0)
        c.setFont(_FN, 5.5); c.setFillColor(CT3)
        c.drawString(mark_x + _mm(5), _line_y(line), "잘못된 마킹: ")
        c.setFont(_FB, 6); c.setFillColor(HexColor("#999999"))
        c.drawString(mark_x + _mm(16), _line_y(line), "✓  △  ─")

    # ══════════════════════════════════════════
    # 답안 영역 — 통합 프레임 + 한국 표준 타이밍
    # ══════════════════════════════════════════
    # 그리기 순서: ① 배경 → ② 내부선 → ③ 외곽 → ④ 텍스트 → ⑤ 버블 → ⑥ 타이밍
    # fill이 stroke를 덮는 문제를 원천 차단.
    # MC_COL_GAP은 visual width에 흡수하여 빈 틈 제거.

    def _answer_area(self, c, doc):
        mc = doc.mc_count
        ec = doc.render_essay_count
        accent = _brand(doc)
        if mc <= 0 and ec <= 0:
            return

        mc_ranges = build_mc_column_ranges(mc)
        nmc = len(mc_ranges)

        has_essay = ec > 0

        # 프레임 범위 (mm)
        frame_x = ANS_X
        frame_w = (PAGE_W - MARGIN_R - frame_x) if has_essay else (
            nmc * MC_COL_W + max(0, nmc - 1) * MC_COL_GAP)

        fx = _mm(frame_x); fw = _mm(frame_w)
        ft = _y(CONTENT_Y); fh = _mm(CONTENT_H)
        fb = ft - fh
        hh = _mm(MC_HEADER_H)
        nw = _mm(MC_NUM_W)
        bt = CONTENT_Y + MC_HEADER_H
        bh = CONTENT_H - MC_HEADER_H

        # 섹션 경계 — visual width가 gap을 흡수하여 빈 틈 없음
        # (type, x_mm, vis_w_mm, data_w_mm, start, end)
        sections = []
        question_numbers_by_section = {}
        for index, column_range in enumerate(mc_ranges):
            ci = column_range["column_index"]
            col_x = frame_x + ci * (MC_COL_W + MC_COL_GAP)
            s = column_range["start"]
            e = column_range["end"]
            if index < nmc - 1 or has_essay:
                vw = MC_COL_W + MC_COL_GAP
            else:
                vw = frame_x + frame_w - col_x
            sections.append(('mc', col_x, vw, MC_COL_W, s, e))
            question_numbers_by_section[col_x] = doc.display_choice_question_numbers[s - 1:e]
        if has_essay:
            ex = frame_x + nmc * (MC_COL_W + MC_COL_GAP)
            essay_columns = doc.essay_columns
            ew = (frame_x + frame_w - ex) / len(essay_columns)
            for index, numbers in enumerate(essay_columns):
                x = ex + index * ew
                sections.append(('essay', x, ew, ew, numbers[0], numbers[-1]))
                question_numbers_by_section[x] = numbers

        # ═══ ① 배경 (fill) — 모든 stroke보다 먼저 ═══
        for typ, sx, vw, dw, ss, se in sections:
            sxp = _mm(sx); vwp = _mm(vw)
            cnt = len(question_numbers_by_section[sx])
            rh = bh / cnt if cnt > 0 else bh

            # 헤더 배경
            c.setFillColor(_brand_tint(doc, 0.96) if typ == 'mc' else C_HDR_ESSAY)
            c.rect(sxp, ft - hh, vwp, hh, fill=1, stroke=0)
            c.setFillColor(accent if typ == 'mc' else C2)
            c.rect(sxp, ft - _mm(0.8), vwp, _mm(0.8), fill=1, stroke=0)

            # 번호 칼럼 배경
            c.setFillColor(C_NUM_BG)
            c.rect(sxp, fb, nw, _mm(bh), fill=1, stroke=0)

            # 지브라 (MC만, 행 높이 충분할 때)
            if typ == 'mc' and rh >= 7.0:
                for qi in range(cnt):
                    if (qi // 5) % 2 == 1:
                        c.setFillColor(C_ZEBRA)
                        c.rect(sxp, _y(bt + qi * rh + rh), vwp, _mm(rh),
                               fill=1, stroke=0)

        # ═══ ② 내부선 ═══
        # 행 구분선
        for typ, sx, vw, dw, ss, se in sections:
            sxp = _mm(sx); vwp = _mm(vw)
            cnt = len(question_numbers_by_section[sx])
            rh = bh / cnt if cnt > 0 else bh
            for qi in range(1, cnt):
                rt_mm = bt + qi * rh
                g10 = (qi % 10 == 0)
                g5 = (qi % 5 == 0)
                if g10:
                    c.setStrokeColor(C_G10); c.setLineWidth(1.0)
                elif g5:
                    c.setStrokeColor(C3); c.setLineWidth(S3)
                else:
                    c.setStrokeColor(C4); c.setLineWidth(S4)
                c.line(sxp, _y(rt_mm), sxp + vwp, _y(rt_mm))

        # 번호 세로선 (가는선)
        c.setStrokeColor(C4); c.setLineWidth(S4)
        for typ, sx, vw, *_rest in sections:
            c.line(_mm(sx) + nw, ft - hh, _mm(sx) + nw, fb)
            if typ == 'essay' and doc.essay_score_questions:
                score_left = _mm(sx + vw - ESSAY_GRID_WIDTH)
                c.line(score_left, ft, score_left, fb)

        # 헤더 가로 구분선 (전체 폭)
        c.setStrokeColor(C2); c.setLineWidth(S2)
        c.line(fx, ft - hh, fx + fw, ft - hh)

        # 컬럼 세로 구분선 — 외곽과 동일 (통일감)
        for i, (_, sx, *_rest) in enumerate(sections):
            if i > 0:
                c.setStrokeColor(C1); c.setLineWidth(S1)
                c.line(_mm(sx), ft, _mm(sx), fb)

        # ═══ ③ 외곽 프레임 — 최상위 (fill에 덮이지 않음) ═══
        c.setStrokeColor(C1); c.setLineWidth(S1)
        c.rect(fx, fb, fw, fh, stroke=1, fill=0)

        # ═══ ④ 텍스트 (헤더 라벨 + 선택지 번호 + 행 번호) ═══
        # 수능 표준: 헤더에 ①②③④⑤ 표시하여 학생이 선택지 위치 즉시 파악
        _CIRCLED = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
        nc = doc.n_choices
        for typ, sx, vw, dw, ss, se in sections:
            sxp = _mm(sx); vwp = _mm(vw)
            cnt = len(question_numbers_by_section[sx])
            rh = bh / cnt if cnt > 0 else bh

            # 헤더: "번호 | 객관식 1번 ~ 20번" 또는 "번호 | 서술형 N문항"
            c.setFont(_FB, 5.5); c.setFillColor(CT2)
            c.drawCentredString(sxp + nw / 2, ft - hh + _mm(1.5), "번호")
            if typ == 'mc':
                section_numbers = question_numbers_by_section[sx]
                is_contiguous = section_numbers == tuple(
                    range(section_numbers[0], section_numbers[-1] + 1)
                )
                lb = (
                    f"객관식 {section_numbers[0]}번 ~ {section_numbers[-1]}번"
                    if is_contiguous
                    else f"객관식 {cnt}문항"
                )
                c.setFont(_FB, 6); c.setFillColor(CT2)
                c.drawCentredString(sxp + nw + (vwp - nw) / 2,
                                    ft - hh + _mm(1.5), lb)
            else:
                c.setFont(_FB, 6); c.setFillColor(CT2)
                essay_header = doc.render_essay_label
                score_width = _mm(ESSAY_GRID_WIDTH) if doc.essay_score_questions else 0
                c.drawCentredString(sxp + nw + (vwp - nw - score_width) / 2,
                                    ft - hh + _mm(1.5), essay_header)
                if score_width:
                    c.drawCentredString(sxp + vwp - score_width / 2,
                                        ft - hh + _mm(1.5), "배점")

            for qi in range(cnt):
                qn = question_numbers_by_section[sx][qi]
                rc = bt + (qi + 0.5) * rh
                c.setFont(_FB, 8); c.setFillColor(CT)
                c.drawCentredString(sxp + nw / 2, _y(rc) - _mm(1.4), str(qn))

        # ═══ ⑤ 버블 ═══
        nc = doc.n_choices
        for typ, sx, vw, dw, ss, se in sections:
            cnt = len(question_numbers_by_section[sx])
            rh = bh / cnt if cnt > 0 else bh
            if typ == 'essay':
                continue

            ax = sx + MC_NUM_W + MC_BUB_PAD
            aw = dw - MC_NUM_W - 2 * MC_BUB_PAD
            bgap = (aw - nc * BUB_W) / (nc + 1)
            bxs = [ax + bgap * (j + 1) + BUB_W * j + BUB_W / 2
                   for j in range(nc)]

            for qi in range(cnt):
                rc = bt + (qi + 0.5) * rh
                for bi, bx_mm in enumerate(bxs):
                    if doc.bubble_labels[bi]:
                        self._answer_bubble(c, bx_mm, rc, doc.bubble_labels[bi])

        # ═══ ⑥ 컬럼 로컬 앵커 (MC 컬럼만) — 답안 프레임 외부 상/하단 ═══
        # engine._compute_column_transforms가 검출해 컬럼별 local affine 잔차 보정.
        # 번호 칼럼 중앙 x, 프레임 외부 1mm 거리. 번호 글자/버블과 겹치지 않음.
        c.setFillColor(black)
        half = COL_ANCHOR_SZ / 2
        for typ, sx, _vw, _dw, _ss, _se in sections:
            if typ != 'mc':
                continue
            ax_cx = sx + MC_NUM_W / 2
            ax_top_cy = CONTENT_Y - COL_ANCHOR_OUTSET - half
            ax_bot_cy = CONTENT_Y + CONTENT_H + COL_ANCHOR_OUTSET + half
            # top anchor (프레임 위)
            c.rect(_mm(ax_cx - half), _y(ax_top_cy + half),
                   _mm(COL_ANCHOR_SZ), _mm(COL_ANCHOR_SZ), fill=1, stroke=0)
            # bottom anchor (프레임 아래)
            c.rect(_mm(ax_cx - half), _y(ax_bot_cy + half),
                   _mm(COL_ANCHOR_SZ), _mm(COL_ANCHOR_SZ), fill=1, stroke=0)

    @staticmethod
    def _answer_bubble(c, x, y, label):
        bx, by = _mm(x), _y(y)
        rx, ry = _mm(BUB_W / 2), _mm(BUB_H / 2)
        c.setStrokeColor(C5)
        c.setLineWidth(S5)
        c.setFillColor(C_BUB_FILL)
        c.ellipse(bx - rx, by - ry, bx + rx, by + ry, stroke=1, fill=1)
        c.setFont(_FB, 6.5)
        c.setFillColor(CT4)
        c.drawCentredString(bx, by - _mm(1.0), label)

    def _essay_score_grid(self, c, doc):
        for question in doc.essay_score_questions:
            for bubble in question["choices"]:
                center = bubble["center"]
                self._answer_bubble(c, center["x"], center["y"], bubble["label"])

        c.setFillColor(black)
        for mark in doc.essay_score_layout_marks:
            if mark["filled"]:
                half = mark["size"] / 2
                c.rect(_mm(mark["x"] - half), _y(mark["y"] + half),
                       _mm(mark["size"]), _mm(mark["size"]), fill=1, stroke=0)

    # ══════════════════════════════════════════
    # 서술형 교사 채점란 — meta_generator.build_essay_score_marks 좌표 그대로
    # ══════════════════════════════════════════
    def _essay_score_marks(self, c, doc: OMRDocument):
        for mark in doc.essay_score_marks:
            strip = mark["strip"]
            sx, sy, sw, sh = (float(strip[k]) for k in ("x", "y", "w", "h"))
            c.setFillColor(HexColor("#f5f6f8"))
            c.setStrokeColor(C3)
            c.setLineWidth(S4)
            c.roundRect(_mm(sx), _y(sy + sh), _mm(sw), _mm(sh), _mm(0.8), stroke=1, fill=1)

            cy = float(mark["anchors"]["left"]["center"]["y"])
            title_x = float(mark["title_x"])
            c.setFont(_FB, 6)
            c.setFillColor(CT2)
            c.drawString(_mm(title_x), _y(cy - 0.2), "교사")
            c.drawString(_mm(title_x), _y(cy + 2.4), "채점")

            for group in mark["groups"]:
                if group.get("label"):
                    c.setFont(_FB, 6 if len(group["label"]) == 1 else 5)
                    c.setFillColor(CT2)
                    c.drawCentredString(
                        _mm(float(group["label_x"]) + float(group["label_w"]) / 2),
                        _y(float(group["cy"]) + 1.0),
                        group["label"],
                    )
                for bubble in group["bubbles"]:
                    bx = _mm(float(bubble["center"]["x"]))
                    by = _y(float(bubble["center"]["y"]))
                    rx = _mm(float(bubble["radius_x"]))
                    ry = _mm(float(bubble["radius_y"]))
                    c.setStrokeColor(C5)
                    c.setLineWidth(S5)
                    c.setFillColor(C_BUB_FILL)
                    c.ellipse(bx - rx, by - ry, bx + rx, by + ry, stroke=1, fill=1)
                    text = f".{bubble['value']}" if group["place"] == "tenths" else str(bubble["value"])
                    c.setFont(_FB, 5.5)
                    c.setFillColor(CT4)
                    c.drawCentredString(bx, by - _mm(0.8), text)

            c.setFillColor(black)
            for side in ("left", "right"):
                anchor = mark["anchors"][side]
                half = float(anchor["size"]) / 2
                ax = float(anchor["center"]["x"])
                ay = float(anchor["center"]["y"])
                c.rect(_mm(ax - half), _y(ay + half), _mm(2 * half), _mm(2 * half), fill=1, stroke=0)
