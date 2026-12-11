"""Preview and queue the exact parent-specific weekly report, using the approved score envelope."""

import hashlib
import json
from uuid import uuid4

from django.core import signing
from django.db.models import Max
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.domains.messaging.alimtalk_content_builders import (
    TYPE_SCORE,
    build_manual_replacements,
    render_alimtalk_preview_text,
)
from apps.domains.messaging.policy import check_recipient_allowed
from apps.domains.messaging.scheduled import create_notification_outboxes, dispatch_outboxes_after_commit
from apps.domains.messaging.services.recipients import resolve_student_message_recipients
from apps.support.messaging.class_guide_envelopes import guide_envelope
from apps.domains.results.models.weekly_guide import WeeklyGuideDispatch, WeeklyGuidePublication
from apps.domains.results.services.weekly_guide import GuideConflict, guide_state, render_reports
from apps.support.results.weekly_guide_publication import reachable_report_parents

TRIGGER = "weekly_class_guide"
TOKEN_SALT = "results.weekly-guide-preview.v1"
PREVIEW_TTL = 300


def _compact_memo(report):
    excerpt = report[:220].rstrip()
    if len(report) > len(excerpt):
        excerpt += "…"
    return excerpt + "\n전체 안내와 피드백은 아래 링크에서 학부모 계정으로 확인해 주세요."


def _prepare(tenant, session, schedule, ids):
    state = guide_state(tenant, session, schedule)
    selected = set(ids)
    students = [r for r in state["students"] if r["enrollment_id"] in selected]
    if len(students) != len(ids):
        raise GuideConflict("수신 대상이 현재 명단과 다릅니다. 최신 명단을 확인해 주세요.")
    # Confirmations lock this session. A new receipt for any selected enrollment
    # advances this marker, even when the reports and publication times are identical.
    last_publication = None
    if any(student["published_at"] for student in students):
        last_publication = WeeklyGuidePublication.objects.filter(
            dispatch__session=session, enrollment_id__in=ids
        ).aggregate(latest=Max("pk"))["latest"]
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
    parents = reachable_report_parents(tenant, contacts)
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
        compact_parent = None
        if len(body) > 1000:
            replacements = replacements_for(_compact_memo(reports[eid]))
            body = render_alimtalk_preview_text(TYPE_SCORE, replacements)
            if len(body) > 1000:
                replacements = replacements_for(
                    "주간 학습 안내 전문을 보려면 아래 링크에서 학부모 계정으로 로그인해 주세요."
                )
                body = render_alimtalk_preview_text(TYPE_SCORE, replacements)
                if len(body) > 1000:
                    blocker = "학원명·강의명·차시명과 연결 주소가 알림톡 글자 수를 초과합니다."
            compact_parent = parents.get(student["student_id"])
            if not compact_parent:
                blocker = "긴 안내문을 열 수 있는 학부모 계정 연결을 확인해 주세요."
        if not phone or not check_recipient_allowed(phone):
            blocker = "발송 가능한 학부모 연락처가 없습니다."
        if not reports[eid]:
            blocker = "보낼 학습 기록이 없습니다. 이번 주 안내나 학생 피드백을 입력해 주세요."
            body = ""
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
                "compact_parent": compact_parent,
                "assessment_scope": sorted(disclosures[eid]),
            }
        )
    digest = hashlib.sha256(
        json.dumps([template_id, route_key, rows], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return rows, digest, template_id, last_publication


def preview_guide(tenant, session, schedule, ids, actor_id):
    rows, digest, _, last_publication = _prepare(tenant, session, schedule, ids)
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
                "last_publication": last_publication,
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
    rows, digest, template_id, last_publication = _prepare(tenant, session, schedule, claim["ids"])
    if last_publication != claim.get("last_publication"):
        raise GuideConflict("미리보기 후 이미 발송이 접수된 학생이 있습니다. 최근 명단을 확인하고 다시 미리봐 주세요.")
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
                compact_parent_user_id=r["compact_parent"],
                assessment_scope=r["assessment_scope"],
            )
            for r in rows
            if r["eligible"]
        ]
    )
    receipt.outbox_ids = [r.pk for r in outboxes]
    receipt.save(update_fields=["outbox_ids"])
    dispatch_outboxes_after_commit(receipt.outbox_ids)
    return {"accepted_count": len(outboxes)}
