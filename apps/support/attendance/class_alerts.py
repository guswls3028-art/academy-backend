"""Opt-in regular-class attendance alerts. Attendance writes never initiate a send."""

import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.services.jsw_academy import default_recipient
from apps.domains.attendance.models import (
    Attendance,
    ClassAttendanceAlertDelivery,
    ClassAttendanceAlertRule,
    ClassAttendanceAlertRun,
)
from apps.domains.lectures.models import Lecture, Session
from apps.domains.lectures.services.schedules import roster_for, schedule_enrollment_ids
from apps.domains.messaging.notification_dispatch import execute_notification_batch
from apps.domains.messaging.selectors import notification_logs_for_business_tenant
from apps.domains.messaging.scheduled import dispatch_outboxes_after_commit
from apps.domains.messaging.alimtalk_content_builders import (
    TYPE_ATTENDANCE,
    build_manual_replacements,
    render_alimtalk_preview_text,
)
from apps.shared.utils.student_contact import student_contact_phone
from apps.shared.utils.pii import mask_phone
from apps.support.messaging.class_guide_envelopes import guide_envelope
from apps.domains.messaging.policy import check_recipient_allowed, get_messaging_disabled_reason, is_messaging_disabled

log = logging.getLogger(__name__)
STATUS_GROUPS = {"check_in": ("PRESENT", "LATE", "ONLINE", "SUPPLEMENT"), "absent": ("ABSENT",)}
AUTO_GRACE = timedelta(hours=1)


def authorized_session(request, session_id, *, lock=False):
    from apps.domains.results.services.weekly_guide_access import require_guide_access

    sessions = (
        Session.objects.select_related("lecture__tenant", "section")
        .filter(
            lecture__tenant=getattr(request, "tenant", None),
            lecture__is_active=True,
            lecture__is_system=False,
            session_type=Session.SessionType.REGULAR,
        )
        .exclude(section__section_type="CLINIC")
    )
    if lock:
        lecture_id = get_object_or_404(sessions.only("id", "lecture_id").select_related(None), pk=session_id).lecture_id
        get_object_or_404(Lecture.objects.select_for_update(), pk=lecture_id, tenant=request.tenant)
        sessions = sessions.filter(lecture_id=lecture_id).select_for_update(of=("self",))
    session = get_object_or_404(sessions, pk=session_id)
    require_guide_access(request, session)
    return session


def can_schedule_alerts(session, actor_id):
    from apps.domains.results.services.weekly_guide_access import guide_membership

    return actor_id is not None and guide_membership(session.lecture.tenant, actor_id) is not None


def preview_receipt(session, user, key):
    from apps.domains.messaging.models import NotificationPreviewToken

    return get_object_or_404(
        NotificationPreviewToken.objects.select_for_update(),
        token=key,
        tenant=session.lecture.tenant,
        session_type="class_attendance",
        session_id=session.pk,
        created_by_id=user.pk,
    )


def teaching_slot(session, scope):
    """A split class must choose a dated roster. Unassigned students have no occurrence."""
    schedules = list(session.schedules.all())
    if schedules:
        return next((s for s in schedules if str(s.pk) == str(scope)), None)
    return session if scope in (None, "0", 0) else None


def due_time(session, slot, rule):
    if not slot or not slot.date:
        return None
    starts = (
        getattr(slot, "start_time", None)
        or getattr(session.section, "start_time", None)
        or getattr(rule, "default_time", None)
    )
    if not starts:
        return None
    return timezone.make_aware(datetime.combine(slot.date, starts), timezone.get_default_timezone()) + timedelta(
        hours=1
    )


def cohort(session, scope):
    tenant = session.lecture.tenant
    ids = schedule_enrollment_ids(tenant=tenant, session_id=session.pk, value=scope)
    roster = roster_for(session).filter(enrollment__status="ACTIVE")
    if ids is not None:
        roster = roster.filter(enrollment_id__in=ids)
    return dict(roster.values_list("enrollment_id", "enrollment__student_id"))


def current_statuses(session, roster):
    return dict(
        Attendance.objects.filter(
            tenant_id=session.lecture.tenant_id,
            session=session,
            enrollment_id__in=roster,
        ).values_list("enrollment_id", "status")
    )


def state(session, scope):
    rule = ClassAttendanceAlertRule.objects.filter(lecture=session.lecture).first()
    roster = cohort(session, scope)
    statuses = current_statuses(session, roster)
    checked = sum(status in STATUS_GROUPS["check_in"] + STATUS_GROUPS["absent"] for status in statuses.values())
    unchecked = sum(statuses.get(eid, "UNSET") == "UNSET" for eid in roster)
    slot = teaching_slot(session, scope)
    due = due_time(session, slot, rule)
    key = slot.pk if slot and slot != session else 0
    run = ClassAttendanceAlertRun.objects.filter(session=session, schedule_key=key).first() if slot else None
    accepted = ClassAttendanceAlertDelivery.objects.filter(
        session=session, enrollment_id__in=roster, current=True
    ).count()
    detail = "예약을 켜면 발송 예정 시각이 남은 정규 수업에 적용됩니다."
    if slot is None:
        detail = "자동 발송 시각을 보려면 실제 수업일을 선택하세요. 수업일 미배정 학생은 자동 발송에서 제외됩니다."
    elif run and run.error:
        detail = run.error
    elif run and run.completed_at:
        detail = "자동 확인이 끝났습니다. 이후 체크한 학생은 남은 출결을 확인해 보낼 수 있습니다."
    elif rule and rule.enabled:
        detail = "예정 시각에 확인된 입실·결석만 발송합니다."
        if not due:
            detail = "수업 날짜와 시작 시각을 입력해 주세요."
        elif due <= rule.activated_at or timezone.now() >= due + AUTO_GRACE:
            detail = "지난 수업은 자동 발송하지 않습니다. 남은 출결을 확인해 보낼 수 있습니다."
    return {
        "enabled": bool(rule and rule.enabled),
        "version": rule.version if rule else 0,
        "default_time": rule.default_time.strftime("%H:%M") if rule and rule.default_time else "",
        "due_at": due.isoformat() if due else None,
        "state": "completed" if run and run.completed_at else "open",
        "checked": checked,
        "unchecked": unchecked,
        "accepted": accepted,
        "excluded": len(roster) - checked,
        "detail": detail,
    }


def prepare(session, scope, *, manual=False):
    tenant = session.lecture.tenant
    send_to = default_recipient(tenant)
    if is_messaging_disabled(tenant.pk):
        raise ValidationError(get_messaging_disabled_reason(tenant.pk))
    roster = cohort(session, scope)
    statuses = current_statuses(session, roster)
    current = ClassAttendanceAlertDelivery.objects.filter(session=session, enrollment_id__in=roster, current=True)
    contact_rejected = Value(False)
    if manual:
        # Only a durable, pre-provider contact rejection permits an explicit replacement.
        # This also covers receipts recorded by earlier workers.
        contact_rejected = Exists(
            notification_logs_for_business_tenant(tenant).filter(
                origin_type="class_attendance_alert",
                origin_id=str(session.pk),
                message_mode="alimtalk",
                target_type__in=("parent", "student"),
                status="failed",
                success=False,
                failure_reason="recipient_contact_changed",
                provider_message_id="",
                recipient_fingerprint__gt="",
                business_idempotency_key__gt="",
                recipient_fingerprint=OuterRef("outbox__recipient_fingerprint"),
                business_idempotency_key=OuterRef("outbox__business_idempotency_key"),
            )
        )
    sent = set()
    replaceable = {}
    for eid, delivery_id, rejected in current.values_list("enrollment_id", "pk", contact_rejected):
        if rejected:
            replaceable[eid] = delivery_id
        else:
            sent.add(eid)
    groups = []
    for kind, allowed in STATUS_GROUPS.items():
        remaining = {sid: eid for eid, sid in roster.items() if statuses.get(eid) in allowed and eid not in sent}
        if not remaining:
            continue
        trigger = "check_in_complete" if kind == "check_in" else "absent_occurred"
        template, url, route_key, reason = guide_envelope(tenant, "attendance", TYPE_ATTENDANCE, trigger)
        if reason:
            raise ValidationError(reason)
        rows = (
            roster_for(session)
            .filter(enrollment_id__in=remaining.values())
            .select_related("schedule_membership__schedule")
        )
        recipients = []
        labels = dict(Attendance._meta.get_field("status").choices)
        for row in rows:
            student = row.enrollment.student
            phone = student_contact_phone(student, send_to, student_first=send_to == "student")
            status = statuses[row.enrollment_id]
            membership = getattr(row, "schedule_membership", None)
            slot = membership.schedule if membership else session
            date = slot.date.isoformat() if slot.date else "미등록"
            clock = getattr(slot, "start_time", None) or getattr(session.section, "start_time", None)
            if clock is None:
                rule = getattr(session.lecture, "classattendancealertrule", None)
                clock = rule.default_time if rule else None
            text = f"{student.name} 학생의 {date} 수업 출결은 ‘{labels[status]}’입니다."
            replacements = build_manual_replacements(
                TYPE_ATTENDANCE,
                text,
                {
                    "강의명": session.lecture.title,
                    "차시명": session.display_label,
                    "강의날짜": date,
                    "강의시간": clock.strftime("%H:%M") if clock else "미등록",
                    "날짜": date,
                    "시간": clock.strftime("%H:%M") if clock else "미등록",
                },
                tenant.name,
                student.name,
                url,
                literal_body=True,
            )
            excluded = not phone or not check_recipient_allowed(phone)
            recipients.append(
                {
                    "enrollment_id": row.enrollment_id,
                    "replaces_delivery_id": replaceable.get(row.enrollment_id),
                    "student_id": student.pk,
                    "student_name": student.name,
                    "schedule_id": membership.schedule_id if membership else 0,
                    "phone_raw": phone,
                    "status": status,
                    "excluded": excluded,
                    "exclude_reason": "발송 가능한 연락처가 없습니다." if excluded else "",
                    "message_body": text,
                    "full_message_body": render_alimtalk_preview_text(TYPE_ATTENDANCE, replacements),
                    "alimtalk_replacements": replacements,
                }
            )
        groups.append(
            {
                "notification_type": kind,
                "solapi_template_id": template,
                "route_key": route_key,
                "message_mode": "alimtalk",
                "send_to": send_to,
                "recipients": recipients,
            }
        )
    return groups


def fingerprint(groups):
    stable = [
        [
            g["notification_type"],
            g["solapi_template_id"],
            g["route_key"],
            [
                [
                    r["enrollment_id"],
                    r["schedule_id"],
                    r["status"],
                    r["phone_raw"],
                    r["excluded"],
                    r["full_message_body"],
                    *([r["replaces_delivery_id"]] if r.get("replaces_delivery_id") else []),
                ]
                for r in g["recipients"]
            ],
        ]
        for g in groups
    ]
    return hashlib.sha256(json.dumps(stable, ensure_ascii=False).encode()).hexdigest()


def admit(session, groups, actor_id, scope, *, automatic=False):
    from apps.domains.messaging.models import ScheduledNotification

    admitted_ids = []
    for group in groups:
        result = execute_notification_batch(
            session.lecture.tenant, group, str(uuid.uuid4()), actor_id, process=False, class_alert_session_id=session.pk
        )
        if result.get("failed_count") or result.get("error"):
            raise ValidationError(result.get("error") or "출결 알림을 접수하지 못했습니다.")
        by_student = {r["student_id"]: r for r in group["recipients"]}
        for notice in ScheduledNotification.objects.filter(pk__in=result["_outbox_ids"]):
            recipient = by_student[notice.payload["target_id"]]
            if recipient.get("replaces_delivery_id"):
                # Manual confirmation holds the session lock. Release the failed admission
                # in the same transaction as its replacement, retaining its outbox and log.
                ClassAttendanceAlertDelivery.objects.filter(
                    pk=recipient["replaces_delivery_id"],
                    session=session,
                    enrollment_id=recipient["enrollment_id"],
                    current=True,
                ).update(current=False)
            ClassAttendanceAlertDelivery.objects.create(
                session=session,
                enrollment_id=recipient["enrollment_id"],
                outbox=notice,
                status=recipient["status"],
                actor_id=actor_id,
                schedule_id=recipient["schedule_id"],
                automatic=automatic,
            )
            admitted_ids.append(notice.pk)
    if not automatic:
        dispatch_outboxes_after_commit(admitted_ids)
    return len(admitted_ids)


def manual_preview(session, scope, actor):
    from apps.domains.messaging.models import NotificationPreviewToken

    now = timezone.now()
    groups = prepare(session, scope, manual=True)
    recipients = [
        {
            "student_name": r["student_name"],
            "body": r["full_message_body"],
            "eligible": not r["excluded"],
            "reason": r["exclude_reason"]
            or (
                f"연락처 변경으로 이전 발송이 중단됐습니다. 수신 번호 {mask_phone(r['phone_raw'])}를 확인해 주세요."
                if r["replaces_delivery_id"]
                else ""
            ),
            "enrollment_id": r["enrollment_id"],
        }
        for g in groups
        for r in g["recipients"]
    ]
    token = NotificationPreviewToken.objects.create(
        token=uuid.uuid4(),
        tenant_id=session.lecture.tenant_id,
        notification_type="class_attendance_alert",
        session_type="class_attendance",
        session_id=session.pk,
        send_to=default_recipient(session.lecture.tenant),
        created_by_id=actor.pk,
        payload={"scope": scope, "digest": fingerprint(groups)},
        expires_at=now + timedelta(minutes=5),
    )
    return {
        "recipients": recipients,
        "eligible_count": sum(r["eligible"] for r in recipients),
        "token": str(token.token),
    }


def run_due_class_alerts(*, lecture_id=None):
    from apps.domains.results.services.weekly_guide_access import require_guide_access

    now = timezone.now()
    today = timezone.localdate(now)
    since = today - timedelta(days=1)
    failures = 0
    rules = ClassAttendanceAlertRule.objects.filter(enabled=True, lecture__is_active=True).select_related(
        "lecture__tenant", "actor"
    )
    if lecture_id is not None:
        rules = rules.filter(lecture_id=lecture_id)
    for rule in rules:
        sessions = (
            Session.objects.filter(lecture=rule.lecture, session_type=Session.SessionType.REGULAR)
            .exclude(
                section__section_type="CLINIC",
            )
            .filter(Q(date__range=(since, today)) | Q(schedules__date__range=(since, today)))
            .distinct()
            .select_related(
                "lecture__tenant",
                "section",
            )
            .prefetch_related("schedules")
        )
        for session in sessions:
            slots = list(session.schedules.all()) or [session]
            for slot in slots:
                due = due_time(session, slot, rule)
                if not due or not (rule.activated_at < due <= now < due + AUTO_GRACE):
                    continue
                scope = str(slot.pk) if slot != session else None
                key = slot.pk if scope else 0
                if ClassAttendanceAlertRun.objects.filter(
                    session=session, schedule_key=key, completed_at__isnull=False
                ).exists():
                    continue
                try:
                    with transaction.atomic():
                        # Serialize admission with manual confirmation and configuration changes.
                        Lecture.objects.select_for_update().get(pk=session.lecture_id)
                        fresh = ClassAttendanceAlertRule.objects.filter(
                            pk=rule.pk, enabled=True, version=rule.version
                        ).first()
                        if not fresh:
                            continue
                        require_guide_access(SimpleNamespace(user=rule.actor, tenant=rule.lecture.tenant), session)
                        current = (
                            Session.objects.select_for_update(of=("self",))
                            .select_related("lecture__tenant", "section")
                            .filter(
                                pk=session.pk,
                                lecture_id=rule.lecture_id,
                                lecture__tenant_id=rule.lecture.tenant_id,
                                lecture__is_active=True,
                                lecture__is_system=False,
                                session_type=Session.SessionType.REGULAR,
                            )
                            .exclude(section__section_type="CLINIC")
                            .first()
                        )
                        if current is None:
                            continue
                        actual_due = due_time(current, teaching_slot(current, scope), fresh)
                        if actual_due != due:
                            continue
                        run, _ = ClassAttendanceAlertRun.objects.get_or_create(
                            session=session, schedule_key=key, defaults={"due_at": due}
                        )
                        if run.completed_at:
                            continue
                        admit(current, prepare(current, scope), rule.actor_id, scope, automatic=True)
                        run.completed_at, run.error, run.due_at = now, "", due
                        run.save(update_fields=["completed_at", "error", "due_at"])
                except Exception:
                    failures += 1
                    log.exception("Class attendance alert admission failed session=%s scope=%s", session.pk, key)
                    failed_run, _ = ClassAttendanceAlertRun.objects.get_or_create(
                        session=session,
                        schedule_key=key,
                        defaults={"due_at": due},
                    )
                    ClassAttendanceAlertRun.objects.filter(pk=failed_run.pk, completed_at__isnull=True).update(
                        error="자동 접수 실패. 담당자 권한과 학원의 알림톡 발신 설정을 확인하세요.",
                    )
    return failures
