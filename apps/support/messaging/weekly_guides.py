"""Preview and queue the exact parent-specific weekly report, using the approved score envelope."""

import hashlib
import json
from uuid import uuid4

from django.core import signing
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.domains.messaging.alimtalk_content_builders import (
    TYPE_SCORE,
    build_manual_replacements,
    render_alimtalk_preview_text,
)
from apps.domains.messaging.policy import check_recipient_allowed
from apps.domains.messaging.scheduled import create_notification_outboxes
from apps.domains.messaging.services.recipients import resolve_student_message_recipients
from apps.support.messaging.class_guide_envelopes import guide_envelope
from apps.domains.results.models.weekly_guide import WeeklyGuideDispatch, WeeklyGuidePublication
from apps.domains.results.services.weekly_guide import GuideConflict, guide_state, render_reports
from apps.domains.students.models import Student

TRIGGER = "weekly_class_guide"
TOKEN_SALT = "results.weekly-guide-preview.v1"
PREVIEW_TTL = 300


def _prepare(tenant, session, schedule, ids):
    state = guide_state(tenant, session, schedule)
    selected = set(ids)
    students = [r for r in state["students"] if r["enrollment_id"] in selected]
    if len(students) != len(ids):
        raise GuideConflict("수신 대상이 현재 명단과 다릅니다. 최신 명단을 확인해 주세요.")
    template_id, url, route_key, reason = guide_envelope(tenant, "grades", TYPE_SCORE, TRIGGER)
    reports, disclosures = render_reports(tenant, session, state, selected)
    contacts = {
        r.student_id: r.phone
        for r in resolve_student_message_recipients(
            tenant,
            [r["student_id"] for r in students],
            send_to="parent",
        )
    }
    linked = set(
        Student.objects.filter(
            tenant=tenant,
            pk__in=contacts,
            deleted_at__isnull=True,
            parent__tenant=tenant,
            parent__user__is_active=True,
            parent__user__tenant_memberships__tenant=tenant,
            parent__user__tenant_memberships__role="parent",
            parent__user__tenant_memberships__is_active=True,
        ).values_list("id", flat=True)
    )
    rows = []
    for student in students:
        eid = student["enrollment_id"]
        phone = contacts.get(student["student_id"], "")
        parent_url = f"{url}/student/weekly-reports/{session.pk}?student={student['student_id']}" if url else ""

        def replacements_for(memo):
            return build_manual_replacements(
                TYPE_SCORE,
                memo,
                {"강의명": session.lecture.title, "차시명": session.display_label},
                tenant.name,
                student["student_name"],
                parent_url,
                literal_body=True,
            )

        replacements = replacements_for(reports[eid])
        body = render_alimtalk_preview_text(TYPE_SCORE, replacements)
        blocker = reason
        if len(body) > 1000:
            percent = student["completion_percent"]
            memo = [
                "주간 학습 안내",
                "이번 주 수업 · " + (state["common"]["this_lesson"][:80] or "미기록"),
                "과제 수행률 · " + ("미기록" if percent is None else f"{percent}%"),
                "학부모 계정으로 아래 링크에서 성적·피드백과 다음 주 계획을 확인해 주세요.",
            ]
            replacements = replacements_for("\n".join(memo))
            body = render_alimtalk_preview_text(TYPE_SCORE, replacements)
            if student["student_id"] not in linked:
                blocker = "긴 안내문을 열 수 있는 학부모 계정 연결을 확인해 주세요."
        if not phone or not check_recipient_allowed(phone):
            blocker = "발송 가능한 학부모 연락처가 없습니다."
        rows.append(
            {
                "enrollment_id": eid,
                "student_id": student["student_id"],
                "student_name": student["student_name"],
                "body": body,
                "phone": phone,
                "eligible": not blocker,
                "reason": blocker,
                "replacements": replacements,
                "full_report": reports[eid],
                "assessment_scope": sorted(disclosures[eid]),
            }
        )
    digest = hashlib.sha256(
        json.dumps([template_id, route_key, rows], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return rows, digest, template_id


def preview_guide(tenant, session, schedule, ids, actor_id):
    rows, digest, _ = _prepare(tenant, session, schedule, ids)
    accepted = sum(row["eligible"] for row in rows)
    token = (
        signing.dumps(
            {
                "id": uuid4().hex,
                "actor": actor_id,
                "tenant": tenant.pk,
                "session": session.pk,
                "schedule": schedule,
                "ids": ids,
                "digest": digest,
            },
            salt=TOKEN_SALT,
        )
        if accepted
        else None
    )
    return {
        "recipients": [
            {k: row[k] for k in ("enrollment_id", "student_name", "body", "eligible", "reason")} for row in rows
        ],
        "token": token,
        "eligible_count": accepted,
    }


def confirm_guide(tenant, session, schedule, token, actor_id):
    # Session lock held by the view across validation, receipt, and all outbox inserts.
    try:
        claim = signing.loads(token, salt=TOKEN_SALT)
    except signing.BadSignature:
        raise ValidationError("유효하지 않은 미리보기입니다.")
    if (claim["tenant"], claim["session"], claim["actor"], claim["schedule"]) != (
        tenant.pk,
        session.pk,
        actor_id,
        schedule,
    ):
        raise ValidationError("현재 사용자 또는 수업의 미리보기가 아닙니다.")
    saved = WeeklyGuideDispatch.objects.filter(token_id=claim["id"], session=session, actor_id=actor_id).first()
    if saved:
        return {"accepted_count": len(saved.outbox_ids)}
    try:
        signing.loads(token, salt=TOKEN_SALT, max_age=PREVIEW_TTL)
    except signing.SignatureExpired:
        raise GuideConflict("미리보기가 만료되었습니다. 내용을 다시 확인해 주세요.")
    rows, digest, template_id = _prepare(tenant, session, schedule, claim["ids"])
    if digest != claim["digest"]:
        raise GuideConflict()
    receipt = WeeklyGuideDispatch.objects.create(
        token_id=claim["id"], session=session, actor_id=actor_id, schedule_id=schedule
    )
    notifications = []
    for row in rows:
        if not row["eligible"]:
            continue
        notifications.append(
            {
                "trigger": TRIGGER,
                "send_at": timezone.now(),
                "payload": {
                    "tenant_id": tenant.pk,
                    "to": row["phone"],
                    "text": row["body"],
                    "message_mode": "alimtalk",
                    "template_id": template_id,
                    "alimtalk_replacements": row["replacements"],
                    "event_type": TRIGGER,
                    "target_type": "parent",
                    "target_id": row["student_id"],
                    "target_name": row["student_name"],
                    "origin_type": TRIGGER,
                    "origin_id": f"{claim['id']}:{row['enrollment_id']}",
                    "actor_id": actor_id,
                    "occurrence_key": f"weekly:{claim['id']}:{row['enrollment_id']}",
                },
            }
        )
    outboxes = create_notification_outboxes(tenant_id=tenant.pk, notifications=notifications)
    WeeklyGuidePublication.objects.bulk_create(
        [
            WeeklyGuidePublication(
                dispatch=receipt,
                enrollment_id=r["enrollment_id"],
                body=r["full_report"],
                assessment_scope=r["assessment_scope"],
            )
            for r in rows
            if r["eligible"]
        ]
    )
    receipt.outbox_ids = [r.pk for r in outboxes]
    receipt.save(update_fields=["outbox_ids"])
    return {"accepted_count": len(outboxes)}
