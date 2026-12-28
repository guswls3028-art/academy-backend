"""Only opaque, tenant-owned input references may travel through the AI queue."""
import re
from datetime import date
from decimal import Decimal


def owned_input(payload: dict, tenant_id) -> str:
    key = str(payload.get("draft_input_key") or "")
    tenant = str(tenant_id or "")
    if (tenant.isdecimal() and payload.get("tenant_id") == tenant
            and re.fullmatch(rf"tenants/{tenant}/tools/teacher-draft/tmp/[a-f0-9]{{32}}\.json", key)):
        return key
    return ""


def contains_contact(value: str) -> bool:
    return bool(re.search(
        r"(?<!\d)01[016789][ .-]?\d{3,4}[ .-]?\d{4}(?!\d)|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)\d{6}-[1-8]\d{6}(?!\d)",
        value,
    ))


def safe_assistant_instruction(value) -> bool:
    """Files, shared links and account details stay in the local task flows."""
    if not isinstance(value, str) or not value.strip() or len(value) > 1000 or contains_contact(value):
        return False

    def without_date(match):
        try:
            date.fromisoformat(match[0])
        except ValueError:
            return match[0]
        return " "

    # Apply the same contact guard to direct API callers and recovered queue inputs.
    redacted = re.sub(r"(?<![\d.-])20\d\d-\d\d-\d\d(?![\d.-])", without_date, value)
    return not re.search(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f@\\]|://|www\.|(?:youtu\.be|youtube\.com|drive\.google\.com)/"
        r"|(?:^|\s)[\w-]+\.[a-z]{2,}\b|\.(?:mov|mp4|mkv|avi|m4v|webm|wmv|mts|jpg|png|heic|pdf)\b"
        r"|[a-z]:/|(?:^|\s)(?:~?/|\.\.?/)\S+|(?:비밀\s*번호|연락처|패스워드|암호|password|bearer)\s*[:= ]"
        r"|\d(?:[.\s()+-]*\d){7,}", redacted, re.I,
    )


def points(value) -> Decimal:
    """Only JSON numbers no more precise than the ordinary grading editor."""
    if type(value) not in (int, float):
        raise ValueError
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or number > Decimal("99999.99") or number.as_tuple().exponent < -2:
        raise ValueError
    return number


def validated_criteria(rows, maximum):
    """Both API and worker enforce the same independent maximum per criterion."""
    if not isinstance(rows, list) or not 2 <= len(rows) <= 8:
        raise ValueError
    labels = set()
    total = Decimal(0)
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"criterion", "maximum"}:
            raise ValueError
        name = row["criterion"]
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 180:
            raise ValueError
        label = " ".join(name.split()).casefold()
        value = points(row["maximum"])
        if label in labels or not value:
            raise ValueError
        total += value
        labels.add(label)
    if total != points(maximum):
        raise ValueError
    return rows
