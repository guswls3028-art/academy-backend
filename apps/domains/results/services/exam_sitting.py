"""A staff-confirmed sitting is evidence about one attempt, never a grading input."""
from __future__ import annotations

from hashlib import sha256
import json

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound

from apps.domains.results.guards.score_edit_lease_guard import require_score_edit_scope_available_for_exam
from apps.domains.results.models import ExamAttempt, ExamResult, Result
from apps.domains.results.services.attempt_placeholders import is_awaiting_omr_objective
from apps.domains.results.services.online_grading_completion import completed_online_result_pairs
from apps.support.results.admin_attempt_history_dependencies import sitting_roster
from apps.support.results.admin_exam_dependencies import (
    lock_enrollment_for_exam_state_transition,
    lock_regular_active_exam_for_tenant,
)


class SittingConflict(APIException):
    status_code = 409
    default_detail = "응시 기록이나 배정이 변경됐습니다. 응시 내역을 다시 확인해 주세요."


def _identity(attempt, tenant_id):
    # An OMR correction can transfer the same attempt row to another enrollment.
    return {
        "tenant_id": tenant_id, "exam_id": attempt.exam_id, "attempt_id": attempt.pk,
        "enrollment_id": attempt.enrollment_id, "fact_boundary": attempt.current_fact_after_id,
    }


def _has_score_evidence(attempt):
    meta = attempt.meta if isinstance(attempt.meta, dict) else {}
    snapshot = meta.get("initial_snapshot")
    return (
        attempt.status == "done"
        and meta.get("status") != "NOT_SUBMITTED" and not is_awaiting_omr_objective(attempt)
        and (
            bool(attempt.submission_id) or meta.get("total_score") is not None
            or (isinstance(snapshot, dict) and snapshot.get("total_score") is not None)
        )
    )


def _completed_ids(tenant, attempts):
    """A mixed paper can already have a done attempt and an objective-only total."""
    complete = set()
    submitted = {}
    for attempt in attempts:
        if attempt.sitting_record is None or not _has_score_evidence(attempt):
            continue
        if attempt.submission_id:
            submitted[attempt.submission_id, attempt.enrollment_id, attempt.exam_id] = attempt.pk
        else:
            complete.add(attempt.pk)
    if not submitted:
        return complete

    # Scope to each submission, not the representative result of a later retake.
    rows = ExamResult.objects.filter(
        submission_id__in=[key[0] for key in submitted], exam__tenant=tenant,
        submission__tenant=tenant, submission__enrollment__tenant=tenant,
        submission__target_type="exam", submission__status__in=("done", "superseded"),
    ).values(
        "id", "submission_id", "submission__enrollment_id", "submission__target_id",
        "submission__source", "submission__status", "exam_id", "status",
        "submission__meta__manual_review__required",
    )
    online = []
    for row in rows:
        key = row["submission_id"], row["submission__enrollment_id"], row["exam_id"]
        if key not in submitted or row["submission__target_id"] != row["exam_id"]:
            continue
        if row["submission__meta__manual_review__required"]:
            continue
        if row["status"] == ExamResult.Status.FINAL:
            complete.add(submitted[key])
        elif row["submission__source"] == "online":
            online.append(row)
    if online:
        canonical = Result.objects.filter(
            target_type="exam", target_id__in=[row["exam_id"] for row in online],
            enrollment_id__in=[row["submission__enrollment_id"] for row in online],
            enrollment__tenant=tenant,
        ).values_list("enrollment_id", "target_id")
        complete.update(submitted[key] for key in completed_online_result_pairs(
            legacy_rows=online, completed_attempt_pairs=set(submitted),
            canonical_pairs=set(canonical), tenant_id=tenant.pk,
        ))
    return complete


def _confirmed(attempt, tenant_id):
    record = attempt.sitting_record
    if not isinstance(record, dict) or record.get("identity") != _identity(attempt, tenant_id):
        return None
    sessions = record.get("sessions")
    if not isinstance(sessions, list) or not sessions:
        return None
    return {
        "kind": "single" if len(sessions) == 1 else "joint",
        "sessions": sessions, "choices": [], "revision": None,
    }


def _unconfirmed(attempt, tenant_id, roster):
    choices = []
    for row in roster:
        if any(at and at > attempt.created_at for at in (row["assigned_at"], row["score_assigned_at"])):
            continue
        if not any(at and at <= attempt.created_at for at in (row["roster_at"], row["attendance_at"])):
            continue
        choices.append({
            "id": row["id"], "title": row["title"], "order": row["regular_order"] or row["order"],
            "lecture_title": row["lecture__title"], "section_label": row["section__label"],
            "date": row["date"].isoformat() if row["date"] else None, "session_type": row["session_type"],
        })
    # Detect changed membership, renamed sessions, a replacement scan or a concurrent regrade.
    revision = None
    if choices:
        basis = [_identity(attempt, tenant_id), attempt.updated_at.isoformat(), attempt.submission_id, choices]
        revision = sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
    return {"kind": "unconfirmed", "sessions": [], "choices": choices, "revision": revision}


def history_sittings(*, tenant, attempts):
    """Called on a single verified (exam, enrollment) history. No query per attempt."""
    rows = {}
    roster = None
    completed = _completed_ids(tenant, attempts)
    for attempt in attempts:
        if attempt.pk not in completed:
            continue
        confirmed = _confirmed(attempt, tenant.pk)
        if confirmed:
            rows[attempt.pk] = confirmed
        elif attempt.sitting_record == {}:
            if roster is None:
                roster = sitting_roster(
                    tenant=tenant, exam_id=attempt.exam_id, enrollment_id=attempt.enrollment_id,
                )
            rows[attempt.pk] = _unconfirmed(attempt, tenant.pk, roster)
    return rows


@transaction.atomic
def confirm_sitting(*, tenant, actor_id, exam_id, enrollment_id, attempt_id, session_ids, revision):
    exam = lock_regular_active_exam_for_tenant(exam_id=exam_id, tenant=tenant)
    require_score_edit_scope_available_for_exam(exam=exam, tenant=tenant)
    try:
        lock_enrollment_for_exam_state_transition(enrollment_id=enrollment_id, tenant=tenant)
    except ObjectDoesNotExist:
        raise NotFound() from None
    attempt = get_object_or_404(
        ExamAttempt.objects.select_for_update(of=("self",)),
        pk=attempt_id, exam_id=exam.pk, enrollment_id=enrollment_id, enrollment__tenant=tenant,
        enrollment__student__tenant=tenant, enrollment__lecture__tenant=tenant,
    )
    if attempt.pk not in _completed_ids(tenant, [attempt]):
        raise SittingConflict()
    saved = _confirmed(attempt, tenant.pk)
    if saved:
        if [s["id"] for s in saved["sessions"]] != sorted(session_ids):
            raise SittingConflict("이미 다른 실시 차시가 기록됐습니다. 응시 내역을 다시 확인해 주세요.")
        return saved
    if attempt.sitting_record != {}:
        raise SittingConflict()
    roster = sitting_roster(tenant=tenant, exam_id=exam_id, enrollment_id=enrollment_id)
    current = _unconfirmed(attempt, tenant.pk, roster)
    requested = set(session_ids)
    selected = [row for row in current["choices"] if row["id"] in requested]
    if current["revision"] != revision or not selected or len(selected) != len(session_ids):
        raise SittingConflict()
    attempt.sitting_record = {
        "identity": _identity(attempt, tenant.pk), "sessions": selected,
        "confirmed_by": actor_id, "confirmed_at": timezone.now().isoformat(),
    }
    # Preserve the timestamps used by existing ranking, score and submission projections.
    attempt.save(update_fields=["sitting_record"])
    return _confirmed(attempt, tenant.pk)
