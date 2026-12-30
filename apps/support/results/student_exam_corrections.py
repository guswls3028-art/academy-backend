"""Staff-only correction state for the exact exam history entries on a student's detail."""
from collections import defaultdict

from rest_framework.serializers import DateTimeField

from apps.domains.progress.models import AssessmentCorrection
from apps.domains.results.models import Result
from apps.domains.results.services.assessment_correction_status import (
    assessment_correction_payload,
    exam_correction_fingerprint,
)
from apps.support.progress.session_calculator_dependencies import get_exam_target_enrollment_pairs_by_session
from apps.support.results.progress_read_dependencies import student_score_roster_pairs


def attach_student_exam_corrections(*, tenant, exams, history, results):
    """Match the score grid's attendance-first roster, exact assignment and current denominator."""
    by_key = {}
    newest = {}
    for result in results:
        pair = (result["enrollment_id"], result["target_id"])
        newest[pair] = max(result["id"], newest.get(pair, 0))
    for exam, source in zip(exams, history, strict=True):
        exam["correction"] = None
        sid, eid, xid = exam["session_id"], exam["enrollment_id"], exam["exam_id"]
        # History can include archived or ambiguous sessions. Never guess the
        # target, or attach a different representative result's staff note.
        if not sid or exam["archived"] or newest[eid, xid] != source["r"]["id"]:
            continue
        by_key[sid, eid, xid] = (exam, source)
    if not by_key:
        return

    enrolled = defaultdict(set)
    requested = defaultdict(set)
    for sid, _, xid in by_key:
        requested[sid].add(xid)
    for sid, eid in student_score_roster_pairs(
        tenant=tenant, enrollment_ids={key[1] for key in by_key},
    ):
        if sid in requested:
            enrolled[sid].add(eid)
    targets = get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session=requested, enrollment_ids_by_session=enrolled,
    )
    eligible = {key for key in by_key if key[1:] in targets[key[0]]}
    if not eligible:
        return

    corrections = {}
    current_ids = set()
    for decision in AssessmentCorrection.objects.filter(
        tenant=tenant, source_type=AssessmentCorrection.SourceType.EXAM,
        session_id__in={k[0] for k in eligible},
        enrollment_id__in={k[1] for k in eligible},
        source_id__in={k[2] for k in eligible},
    ):
        key = (decision.session_id, decision.enrollment_id, decision.source_id)
        if key in eligible:
            corrections[key] = decision
            if decision.completed and decision.source_fingerprint:
                current_ids.add(by_key[key][1]["r"]["id"])

    # Only completed decisions with a result version need the question items.
    current = {result.pk: result for result in Result.objects.filter(
        id__in=current_ids, target_type="exam",
    ).prefetch_related("items")}
    timestamp = DateTimeField()
    for key in eligible:
        exam, source = by_key[key]
        decision = corrections.get(key)
        maximum = float(source["info"]["max_score"] or 100.0)
        result = current.get(source["r"]["id"])
        fingerprint = None
        if result is not None:
            if (result.enrollment_id, result.target_id) != key[1:]:
                continue
            fingerprint = exam_correction_fingerprint(
                result=result, items=result.items.all(), current_max_score=maximum,
            )
        payload = assessment_correction_payload(
            source_type=AssessmentCorrection.SourceType.EXAM,
            score=None if source["initial_score"].not_submitted else exam["total_score"],
            max_score=maximum, source_fingerprint=fingerprint, correction=decision,
        )
        exam["correction"] = {
            "correction_status": payload["correction_status"],
            "correction_note": payload["correction_note"],
            "correction_updated_at": timestamp.to_representation(payload["correction_updated_at"]),
        }
