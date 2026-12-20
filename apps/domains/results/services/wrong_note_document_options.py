"""Data-only options shared by the API and Tools consumer. No user-provided markup."""
import re
import unicodedata


def normalize_options(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.keys() - {
        "title", "accent", "writing_space_mm", "layout", "prompt", "template_id",
    }:
        raise ValueError("지원하지 않는 오답노트 설정입니다.")
    result = {}
    if "title" in raw:
        title = raw["title"]
        if (not isinstance(title, str) or len(title) > 80
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} or c in "\ufffe\uffff" for c in title)):
            raise ValueError("제목은 한 줄로 80자 이내로 입력해 주세요.")
        if title.strip():
            result["title"] = title.strip()
    if "accent" in raw:
        color = raw["accent"]
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
            raise ValueError("강조색은 #244468처럼 입력해 주세요.")
        result["accent"] = color.upper()
    if "writing_space_mm" in raw:
        height = raw["writing_space_mm"]
        if type(height) is not int or not 0 <= height <= 60:
            raise ValueError("풀이 공간은 0~60mm 사이의 정수로 입력해 주세요.")
        result["writing_space_mm"] = height
    if "prompt" in raw:
        value = raw["prompt"]
        if (not isinstance(value, str) or len(value) > 60
                or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in value)):
            raise ValueError("풀이 안내를 한 줄로 60자 이내로 입력해 주세요.")
        if value.strip():
            result["prompt"] = value.strip()
    if "layout" in raw:
        if raw["layout"] not in ("journal", "compact"):
            raise ValueError("기본 양식을 다시 선택해 주세요.")
        result["layout"] = raw["layout"]
    if "template_id" in raw:
        pk = raw["template_id"]
        if type(pk) is not int or not 1 <= pk < 2**53:
            raise ValueError("학원 양식을 다시 선택해 주세요.")
        result["template_id"] = pk
    return result or None


def light_background(color):
    def linear(channel):
        v = int(channel, 16) / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(color[i:i + 2]) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.179
