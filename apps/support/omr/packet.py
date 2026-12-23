"""Opaque page markers. No enrollment or user identifier is printed or granted access."""

import re
import secrets

from django.utils.crypto import constant_time_compare, salted_hmac

from .contract_builder import build_omr_sheet_contract
from .document_dependencies import resolve_template_exam_for_tenant
from .view_dependencies import get_exam_for_omr_document

_FRONT = re.compile(r"H1:([1-9][0-9]{0,18}):([0-9A-F]{14}):1([234]):[0-9A-F]{20}")
_PACKET_ERROR = "이 시험의 묶음 번호가 아닙니다. 시험과 답안지 구성을 확인하고 다시 스캔해 주세요."


def _markers(scope: str, exam_id: int, family: str, count: int) -> list[str]:
    pages = []
    for index in range(1, count + 1):
        prefix = f"H1:{exam_id}:{family}:{index}{count}"
        tag = salted_hmac("omr.packet.v1", f"{scope}:{prefix}", algorithm="sha256").hexdigest()[:20]
        pages.append(f"{prefix}:{tag.upper()}")
    return pages


def issue_packets(*, tenant, exam, doc, count: int, copies: int):
    template = resolve_template_exam_for_tenant(exam, tenant)
    sheet = getattr(template, "sheet", None)
    if not sheet or not (2 <= count <= 4 and 1 <= copies <= 30):
        raise ValueError("시험 문항을 저장하고 2~4쪽, 1~30부를 선택해 주세요.")
    contract = build_omr_sheet_contract(sheet=sheet, exam=exam)
    if (
        not contract.essay_count
        or tuple(contract.objective_question_numbers) != doc.resolved_choice_question_numbers
        or tuple(contract.essay_question_numbers) != doc.resolved_essay_question_numbers
        or not all(question.exam_question_id for question in contract.questions)
    ):
        raise ValueError("저장된 서술형 문항을 포함한 시험 구성으로 인쇄해 주세요.")
    scope = f"{tenant.pk}:{contract.fingerprint()}"
    return [_markers(scope, exam.pk, secrets.token_hex(7).upper(), count) for _ in range(copies)]


def validate_front(front, *, tenant_id: int, exam_id: int, fingerprint: str):
    match = _FRONT.fullmatch(front) if isinstance(front, str) else None
    if not match or match.group(1) != str(exam_id):
        raise ValueError(_PACKET_ERROR)
    pages = _markers(f"{tenant_id}:{fingerprint}", exam_id, match.group(2), int(match.group(3)))
    if not constant_time_compare(pages[0], front):
        raise ValueError(_PACKET_ERROR)
    return pages


def check_upload_packets(*, fronts, tenant, exam_id, sheet, size):
    if len(fronts) != size:
        raise ValueError("파일마다 첫 쪽의 묶음 번호를 확인해 주세요.")
    exam = get_exam_for_omr_document(tenant=tenant, exam_id=exam_id)
    fingerprint = build_omr_sheet_contract(sheet=sheet, exam=exam).fingerprint()
    present = [front for front in fronts if front]
    if not present or len(set(present)) != len(present):
        raise ValueError("같은 묶음이 두 번 포함됐습니다. 한 부씩 선택해 주세요.")
    return [
        validate_front(front, tenant_id=tenant.pk, exam_id=exam_id, fingerprint=fingerprint)
        if front else None for front in fronts
    ]
