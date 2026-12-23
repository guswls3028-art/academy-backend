"""Shared Alimtalk contract for the manual school report web-link card."""

import re

from apps.domains.messaging.tenant_channels import build_template_fingerprint


SUBTITLE = "내신 성적표 제출 안내"
TITLE = "#{시험명}"
BODY = (
    "#{학생이름}님, #{학원명}에서 #{시험명} 성적표 제출을 요청했습니다.\n\n"
    "제출 방법\n"
    "① 아래 버튼을 눌러 학생 계정으로 로그인해 주세요.\n"
    "② 점수를 직접 입력하거나 성적표 파일을 첨부해 주세요."
)
BUTTON_NAME = "성적표 제출하기"
ADDRESS = "성적표제출주소"
BUTTON_URL = "https://#{" + ADDRESS + "}"
VARIABLES = frozenset({"학원명", "학생이름", "시험명", ADDRESS})
PROVIDER_FIELDS = {
    "content": BODY,
    "messageType": "BA",
    "emphasizeType": "TEXT",
    "emphasizeTitle": TITLE,
    "emphasizeSubtitle": SUBTITLE,
    "securityFlag": False,
    "buttons": [{
        "buttonType": "WL", "buttonName": BUTTON_NAME,
        "linkMo": BUTTON_URL, "linkPc": BUTTON_URL, "targetOut": False,
    }],
}


def matches_provider(source):
    return (
        source.get("categoryCode") == "004001"
        and build_template_fingerprint(source) == build_template_fingerprint(PROVIDER_FIELDS)
    )


def matches_template(template):
    return (
        template.is_system and template.category == "grades"
        and template.subject == SUBTITLE and template.body == BODY
    )


def render(academy, student, exam, url):
    """The registered WL button supplies the scheme on mobile and desktop."""
    if not url.startswith("https://"):
        raise ValueError("성적표 제출 주소를 확인해 주세요.")
    values = {"학원명": academy, "학생이름": student, "시험명": exam, ADDRESS: url.removeprefix("https://")}
    body = re.sub(r"#\{([^}]+)\}", lambda match: values[match[1]], BODY)
    preview = f"{SUBTITLE}\n{exam}\n\n{body}\n\n[{BUTTON_NAME}]\n{url}"
    return values, body, preview
