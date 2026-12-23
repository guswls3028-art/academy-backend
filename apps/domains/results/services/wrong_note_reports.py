"""Collect optional review suggestions without creating assessment results or submissions."""

import hashlib
import json
from collections import defaultdict

from django.db import transaction
from django.db.models import F, Q
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.domains.results.models import WrongNoteCollection, WrongNoteReport
from apps.domains.results.services.range_wrong_note_service import WrongNoteRange
from apps.support.results.wrong_note_report_dependencies import (
    assigned_materials, lock_report_lecture, question_revisions, student_enrollments,
)


class ReportConflict(APIException):
    status_code = 409
    default_detail = "자료나 제출 내용이 바뀌었습니다. 새로고침한 뒤 다시 확인해 주세요."


def _version(*parts):
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def _sheet(exam, revisions):
    if not exam:
        return "", []
    rows = revisions.get(exam.effective_structure_exam_id, [])
    numbers = [row["number"] for row in rows]
    version = _version(exam.pk, exam.segmentation_status, rows)
    if (not 1 <= len(rows) <= 100 or numbers[0] < 1 or len(set(numbers)) != len(rows)
            or rows[0]["sheet__total_questions"] != len(rows)
            or rows[0]["sheet__exam__answer_key__updated_at"] is None):
        return version, []
    return version, numbers


def _collection_version(lecture_id, key, sheet, collection):
    return _version(lecture_id, key, sheet, collection.revision if collection else 0)


def _report_data(collection, enrollment_id, report, *, staff=False):
    return {
        "numbers": report.numbers if report else None,
        "version": _version(
            collection.pk, collection.sheet_version, "staff" if staff else collection.revision, enrollment_id,
            report.revision if report else 0,
        ),
    }


def _collections(tenant, lecture_ids):
    return WrongNoteCollection.objects.filter(
        lecture_id__in=lecture_ids, lecture__tenant=tenant,
    ).filter(Q(exam__tenant=tenant) | Q(homework__tenant=tenant))


def _current_reports(tenant, collection_ids, enrollment_ids):
    return WrongNoteReport.objects.filter(
        collection_id__in=collection_ids, sheet_version=F("collection__sheet_version"),
        collection__lecture__tenant=tenant, enrollment_id__in=enrollment_ids,
        enrollment__tenant=tenant, enrollment__student__tenant=tenant,
        enrollment__lecture_id=F("collection__lecture_id"),
    ).order_by("enrollment_id")


def add_collection_info(*, scope, tenant, lecture_id, lock=False):
    """Called by staff range reads and explicit imports only, never the document worker."""
    queries = _collections(tenant, [lecture_id]).filter(
        Q(exam_id__in=[pk for kind, pk in scope.sources if kind == "exam"])
        | Q(homework_id__in=[pk for kind, pk in scope.sources if kind == "homework"])
    )
    if lock:
        queries = queries.select_for_update(of=("self",)).order_by("pk")
    collections = {row.source: row for row in queries}
    revisions = question_revisions(tenant=tenant, exams=[s.material for s in scope.sources.values()])
    eligible = defaultdict(set)
    assignments = assigned_materials(tenant=tenant, enrollments=scope.students, sources=scope.sources)
    for eid, kind, pk in assignments:
        eligible[kind, pk].add(eid)
    current = {}
    for key, source in scope.sources.items():
        sheet, numbers = _sheet(source.material, revisions)
        collection = collections.get(key)
        complete = bool(numbers and numbers == sorted(source.items))
        matches = bool(collection and collection.sheet_version == sheet and complete)
        assigned = sorted(source.enrolled & eligible[key])
        source.info.update(
            collection_enabled=bool(matches and collection.enabled),
            collection_available=bool(complete and assigned),
            collection_enrollment_ids=assigned,
            collection_version=_collection_version(lecture_id, key, sheet, collection),
            reports=[],
        )
        if matches:
            current[collection.pk] = (collection, source)
    for report in _current_reports(tenant, current, scope.students):
        collection, source = current[report.collection_id]
        if report.enrollment_id in eligible[collection.source] and report.enrollment_id in source.enrolled:
            source.info["reports"].append({
                "enrollment_id": report.enrollment_id,
                **_report_data(collection, report.enrollment_id, report, staff=True),
            })


def verify_imports(*, scope, tenant, lecture_id, students):
    imports = [
        (student["enrollment_id"], source)
        for student in students for source in student["sources"] if "report_version" in source
    ]
    add_collection_info(scope=scope, tenant=tenant, lecture_id=lecture_id, lock=True)
    reports = {
        (key, row["enrollment_id"]): row
        for key, source in scope.sources.items() for row in source.info["reports"]
    }
    for enrollment_id, source in imports:
        report = reports.get(((source["type"], source["id"]), enrollment_id))
        if (not report or source["report_version"] != report["version"]
                or sorted(source["numbers"]) != report["numbers"]):
            raise ReportConflict()


@transaction.atomic
def set_collection(*, tenant, data):
    lecture_id = data["lecture_id"]
    if not lock_report_lecture(tenant=tenant, lecture_id=lecture_id):
        raise NotFound("강의를 다시 선택해 주세요.")
    key = (data["type"], data["id"])
    scope = WrongNoteRange(
        tenant_id=tenant.pk, lecture_id=lecture_id, first=1, last=2147483647, selection=[data],
    )
    source = scope.sources.get(key)
    if not source:
        raise NotFound("이 강의의 시험 또는 과제를 다시 선택해 주세요.")
    collection = _collections(tenant, [lecture_id]).select_for_update(of=("self",)).filter(
        **{key[0] + "_id": key[1]},
    ).first()
    revisions = question_revisions(tenant=tenant, exams=[source.material])
    sheet, numbers = _sheet(source.material, revisions)
    if data["expected_version"] != _collection_version(lecture_id, key, sheet, collection):
        raise ReportConflict()
    if data["enabled"] and (not numbers or numbers != sorted(source.items)):
        raise ValidationError({"detail": "모든 문항의 문제와 정답이 준비된 자료(1~100문항)만 열 수 있습니다."})
    if data["enabled"] and not assigned_materials(tenant=tenant, enrollments=source.enrolled, sources=[key]):
        raise ValidationError({"detail": "진행 중인 강의의 차시와 자료에 학생을 먼저 배정해 주세요."})
    if not collection and data["enabled"]:
        collection = WrongNoteCollection.objects.create(
            lecture_id=lecture_id, enabled=True, sheet_version=sheet, **{key[0] + "_id": key[1]},
        )
    elif collection and (collection.enabled != data["enabled"] or collection.sheet_version != sheet):
        collection.enabled = data["enabled"]
        collection.sheet_version = sheet
        collection.revision += 1
        collection.save(update_fields=["enabled", "sheet_version", "revision", "updated_at"])
    return {
        "collection_enabled": data["enabled"],
        "collection_version": _collection_version(lecture_id, key, sheet, collection),
    }


def _student_rows(*, tenant, student, session_id=None, edit=None):
    enrollments = student_enrollments(
        tenant=tenant, student=student, enrollment_id=edit["enrollment_id"] if edit else None, lock=bool(edit),
    )
    if edit and not enrollments:
        raise NotFound("수강 정보를 확인해 주세요.")
    query = _collections(tenant, enrollments.values()).filter(enabled=True)
    if edit:
        query = query.select_for_update(of=("self",)).filter(**{edit["type"] + "_id": edit["id"]})
    collections = list(query.select_related("lecture", "exam__sheet", "homework__source_exam__sheet"))
    if not collections:
        return
    assignments = assigned_materials(
        tenant=tenant, enrollments=enrollments, sources=[c.source for c in collections], session_id=session_id,
    )
    materials = {(c.lecture_id, *c.source): c for c in collections}
    assigned = {materials[(enrollments[eid], kind, pk)] for eid, kind, pk in assignments
                if (enrollments[eid], kind, pk) in materials}
    revisions = question_revisions(
        tenant=tenant, exams=[c.exam if c.exam_id else c.homework.source_exam for c in assigned],
    )
    reports = {(r.collection_id, r.enrollment_id): r for r in _current_reports(
        tenant, [c.pk for c in assigned], enrollments,
    )}
    for (eid, kind, pk), order in assignments.items():
        collection = materials.get((enrollments[eid], kind, pk))
        if not collection:
            continue
        material = collection.exam if kind == "exam" else collection.homework.source_exam
        sheet, numbers = _sheet(material, revisions)
        if not numbers or collection.sheet_version != sheet:
            continue
        report = reports.get((collection.pk, eid))
        yield collection, report, {
            "lecture_id": collection.lecture_id, "lecture_title": collection.lecture.title,
            "enrollment_id": eid, "type": kind, "id": pk,
            "title": (collection.exam if kind == "exam" else collection.homework).title,
            "session_order": order, "question_numbers": numbers, **_report_data(collection, eid, report),
        }


def student_reports(*, tenant, student, session_id=None):
    rows = _student_rows(tenant=tenant, student=student, session_id=session_id)
    return sorted(
        (row for _, _, row in rows),
        key=lambda r: (r["lecture_id"], -r["session_order"], r["type"], r["id"]),
    )


@transaction.atomic
def save_report(*, tenant, student, data):
    entry = next(_student_rows(tenant=tenant, student=student, edit=data), None)
    if not entry:
        raise ReportConflict()
    collection, report, row = entry
    if data["expected_version"] != row["version"]:
        raise ReportConflict()
    numbers = sorted(data["numbers"])
    if len(set(numbers)) != len(numbers) or not set(numbers).issubset(row["question_numbers"]):
        raise ValidationError({"numbers": "현재 자료에 있는 문항 번호를 중복 없이 선택해 주세요."})
    if not report:
        report = WrongNoteReport.objects.create(
            collection=collection, enrollment_id=row["enrollment_id"],
            sheet_version=collection.sheet_version, numbers=numbers,
        )
    elif numbers != report.numbers:
        report.numbers = numbers
        report.revision += 1
        report.save(update_fields=["numbers", "revision", "updated_at"])
    return _report_data(collection, row["enrollment_id"], report)
