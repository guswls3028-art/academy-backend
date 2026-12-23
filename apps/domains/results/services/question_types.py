"""Teacher-owned labels only. All writers serialize on the active tenant."""

import hashlib
import json
import unicodedata

from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare, salted_hmac
from rest_framework.exceptions import APIException, ValidationError

from apps.core.models import Tenant
from apps.domains.results.models import ExamQuestionTypeAssignment, QuestionTypeDefinition
from apps.support.results.question_type_dependencies import type_exam, type_questions


class TypeConflict(APIException):
    status_code = 409
    default_detail = "문항 유형 또는 시험이 변경되었습니다. 새로고침 후 다시 시도해 주세요."


def lock_catalog(tenant):
    # Includes the initially empty catalog. This lock also protects unused-only deletion.
    get_object_or_404(Tenant.objects.select_for_update(no_key=True), pk=tenant.pk, is_active=True)


def version_for(*args):
    return salted_hmac(
        "results.question_types", json.dumps(args, sort_keys=True, default=str), algorithm="sha256",
    ).hexdigest()


def check_version(current, supplied):
    if not supplied:
        raise ValidationError("버전 정보가 필요합니다.")
    if not constant_time_compare(current, supplied):
        raise TypeConflict()


def normalize_type(subject, unit, name):
    fields = {}
    identity = []
    for key, label, text, limit in [
        ("subject", "과목", subject, 60), ("unit", "단원", unit, 100), ("name", "유형", name, 100),
    ]:
        if not isinstance(text, str) or any(unicodedata.category(c).startswith("C") for c in text):
            raise ValueError(f"{label}에는 줄바꿈과 제어 문자 없이 텍스트를 입력해 주세요.")
        # Keep math notation such as x² distinct from x2. Only fold full-width
        # ASCII and case when matching otherwise equivalent names.
        value = " ".join(unicodedata.normalize("NFC", text).split())
        folded = "".join(chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c for c in value).casefold()
        if not value and key != "subject":
            raise ValueError(f"{label}을 입력해 주세요.")
        if len(value) > limit:
            raise ValueError(f"{label}은 {limit}자까지 입력할 수 있습니다.")
        if folded.startswith(("=", "+", "-", "@")):
            raise ValueError(f"{label}의 첫 글자에 수식 기호를 사용할 수 없습니다.")
        fields[key] = value
        identity.append(folded)
    key = json.dumps(identity).encode()
    fields["identity_key"] = hashlib.sha256(key).hexdigest()
    return fields


def catalog(tenant):
    rows = list(QuestionTypeDefinition.objects.filter(tenant=tenant).annotate(
        usage_count=Count("assignments", filter=Q(
            assignments__exam__tenant=tenant, assignments__question__sheet__exam__tenant=tenant,
        )),
    ).order_by("subject", "unit", "name", "id").values(
        "id", "subject", "unit", "name", "usage_count", "updated_at",
    ))
    version = version_for("catalog", tenant.pk, rows)
    for row in rows:
        del row["updated_at"]
    return {"version": version, "items": rows}


def change_type(tenant, data, *, type_id=None, remove=False):
    lock_catalog(tenant)
    definitions = QuestionTypeDefinition.objects.filter(tenant=tenant)
    if type_id is not None:
        current = get_object_or_404(definitions, pk=type_id)
        check_version(catalog(tenant)["version"], data.get("expected_version"))
        if remove:
            if current.assignments.exists():
                raise TypeConflict("배정된 문항이 있는 유형입니다. 배정을 해제한 후 삭제해 주세요.")
            current.delete()
            return catalog(tenant)
    else:
        current = QuestionTypeDefinition(tenant=tenant)
    try:
        fields = normalize_type(*(data.get(key, getattr(current, key)) for key in ("subject", "unit", "name")))
    except ValueError as exc:
        raise ValidationError({"detail": str(exc)}) from exc
    if definitions.filter(identity_key=fields["identity_key"]).exclude(pk=type_id).exists():
        raise TypeConflict("같은 과목과 단원에 이미 등록된 유형입니다.")
    for key, value in fields.items():
        setattr(current, key, value)
    current.save()
    return catalog(tenant)


def assignments(exam):
    return ExamQuestionTypeAssignment.objects.filter(
        exam=exam, definition__tenant_id=exam.tenant_id, question__sheet__exam__tenant_id=exam.tenant_id,
    )


def exam_types(tenant, exam_id, *, update=None):
    if update is not None:
        lock_catalog(tenant)
    exam = type_exam(tenant, exam_id, lock=update is not None)
    questions = type_questions(exam, lock=update is not None)
    # The catalog revision covers renames without invalidating another exam's editor on assignment.
    definitions = dict(QuestionTypeDefinition.objects.filter(tenant=tenant).values_list("id", "updated_at"))

    def snapshot():
        rows = list(assignments(exam).order_by("question_id").values_list(
            "question_id", "definition_id", "id", "updated_at",
        ))
        links = {qid: tid for qid, tid, _, _ in rows}
        return {
            "version": version_for("exam", tenant.pk, exam.pk, exam.updated_at, definitions, questions, rows),
            "questions": [
                {"question_id": q["id"], "question_number": q["number"], "type_id": links.get(q["id"])}
                for q in questions
            ],
        }

    current = snapshot()
    if update is None:
        return current
    check_version(current["version"], update["expected_version"])
    requested = {row["question_id"]: row["type_id"] for row in update["questions"]}
    if len(requested) != len(update["questions"]) or set(requested) != {q["id"] for q in questions}:
        raise ValidationError("현재 시험의 모든 문항을 한 번씩 지정해 주세요.")
    if any(tid is not None and tid not in definitions for tid in requested.values()):
        raise ValidationError("사용할 수 없는 문항 유형입니다.")
    links = {row["question_id"]: row["type_id"] for row in current["questions"]}
    unchanged = [qid for qid, tid in requested.items() if tid is not None and links[qid] == tid]
    assignments(exam).exclude(question_id__in=unchanged).delete()
    ExamQuestionTypeAssignment.objects.bulk_create([
        ExamQuestionTypeAssignment(exam=exam, question_id=qid, definition_id=tid)
        for qid, tid in requested.items() if tid is not None and links[qid] != tid
    ])
    return snapshot()
