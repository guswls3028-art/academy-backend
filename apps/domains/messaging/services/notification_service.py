# apps/support/messaging/services/notification_service.py
"""
이벤트 기반 알림 발송 — send_event_notification
"""

import logging
import re

from apps.core.services.jsw_academy import jsw_enabled
from apps.shared.utils.student_contact import student_contact_phone

logger = logging.getLogger(__name__)


def send_clinic_reminder_for_students(*, session_id: int):
    from apps.support.clinic.session_dependencies import (
        send_clinic_reminder_for_students as _send_clinic_reminder_for_students,
    )

    return _send_clinic_reminder_for_students(session_id=session_id)


def send_due_clinic_reminders(
    *,
    now=None,
    tenant_id: int | None = None,
    window_minutes: int = 5,
    dry_run: bool = False,
) -> dict:
    from apps.support.clinic.session_dependencies import (
        send_due_clinic_reminders as _send_due_clinic_reminders,
    )

    return _send_due_clinic_reminders(
        now=now,
        tenant_id=tenant_id,
        window_minutes=window_minutes,
        dry_run=dry_run,
    )


def send_event_notification(
    tenant,
    trigger: str,
    student,
    send_to: str | None = None,  # "parent" | "student"
    context: dict = None,
    send_at=None,
) -> bool:
    """
    이벤트 기반 자동 알림톡 발송.
    AutoSendConfig에서 enabled 확인 → 템플릿 resolve → enqueue.

    Args:
        tenant: Tenant 인스턴스
        trigger: AutoSendConfig.Trigger 값 (예: "check_in_complete")
        student: Student 인스턴스 (name, phone, parent_phone 필요)
        send_to: "parent" (학부모) 또는 "student"
        context: 추가 치환 변수 dict (예: {"강의명": "수학A반", "차시명": "3차시"})

    Returns:
        bool: enqueue 성공 여부
    """
    from apps.domains.messaging.selectors import get_auto_send_config
    from apps.domains.messaging.policy import (
        SCHOOL_REPORT_REQUEST_TRIGGER,
        get_owner_tenant_id,
        get_trigger_policy,
        is_messaging_disabled,
        MessagingPolicyError,
        is_event_dry_run,
    )
    from apps.domains.messaging.alimtalk_content_builders import (
        get_solapi_template_id as get_unified_tid,
        get_template_type,
        build_unified_replacements,
    )
    from .url_helpers import get_tenant_site_url

    if trigger == SCHOOL_REPORT_REQUEST_TRIGGER or get_trigger_policy(trigger) == "DISABLED":
        logger.info(
            "send_event_notification skipped: trigger=%s policy disabled",
            trigger,
        )
        return False

    if is_messaging_disabled(tenant.id):
        logger.info("send_event_notification skipped: tenant_id=%s messaging disabled", tenant.id)
        return False

    # Dry-run 모드: 로그만 남기고 실발송 안 함
    if is_event_dry_run(trigger):
        student_name = getattr(student, "name", "?")
        logger.info(
            "send_event_notification DRY-RUN: trigger=%s tenant=%s student=%s send_to=%s (not sending)",
            trigger, tenant.id, student_name, send_to,
        )
        return False

    # 1) 현재 테넌트의 config 조회: enabled/delay/body memo만 사용한다.
    #    알림톡 검수 템플릿과 PFID는 공용 owner SSOT에서만 resolve한다.
    config = get_auto_send_config(tenant.id, trigger)
    if not config or not config.enabled:
        logger.debug(
            "send_event_notification skipped: trigger=%s tenant=%s (config not found or disabled)",
            trigger, tenant.id,
        )
        return False

    content_template = config.template
    if not content_template:
        logger.debug("send_event_notification skipped: trigger=%s no template linked", trigger)
        return False
    if int(getattr(content_template, "tenant_id", tenant.id)) != int(tenant.id):
        logger.error(
            "send_event_notification blocked: trigger=%s template tenant mismatch",
            trigger,
        )
        return False

    owner_id = get_owner_tenant_id()
    owner_config = get_auto_send_config(owner_id, trigger)
    owner_template = owner_config.template if owner_config else None
    if owner_template and int(getattr(owner_template, "tenant_id", owner_id)) != int(owner_id):
        logger.error(
            "send_event_notification blocked: trigger=%s owner template tenant mismatch",
            trigger,
        )
        return False
    owner_solapi_template_id = (owner_template.solapi_template_id or "").strip() if owner_template else ""
    owner_solapi_approved = bool(
        owner_template
        and owner_solapi_template_id
        and owner_template.solapi_status == "APPROVED"
    )

    effective_mode = (config.message_mode or "alimtalk").strip().lower()
    if effective_mode != "alimtalk":
        logger.error(
            "send_event_notification blocked: trigger=%s tenant=%s non-Alimtalk mode=%s",
            trigger, tenant.id, effective_mode,
        )
        return False

    # ── 통합 알림톡 템플릿 감지 ──
    # 트리거에 매핑된 통합 템플릿이 있으면 해당 ID 사용
    unified_type = get_template_type(trigger)
    unified_tid = get_unified_tid(trigger)
    use_unified = bool(unified_tid)
    if unified_type and not unified_tid:
        logger.error(
            "send_event_notification BLOCKED: trigger=%s mapped_template=%s has no registered Solapi SID",
            trigger,
            unified_type,
        )
        return False

    if not use_unified and not owner_solapi_approved:
        logger.debug(
            "send_event_notification skipped: trigger=%s no exact approved owner template",
            trigger,
        )
        return False

    # 수신자 전화번호
    target_teacher = None
    if send_to == "clinic_teacher":
        if trigger != "clinic_reservation_created" or not (context or {}).get("_booking_teacher_id"):
            return False
        from apps.domains.clinic.contracts import booking_notice_teacher, teacher_mobile

        target_teacher = booking_notice_teacher(tenant.id, context["_participant_id"], context["_booking_teacher_id"])
        phone = teacher_mobile(target_teacher)
        if phone and phone in {student_contact_phone(student, role) for role in ("student", "parent")}:
            return True
    else:
        student_first = jsw_enabled(tenant)
        if send_to is None:
            send_to = "student" if student_first else "parent"
        phone = student_contact_phone(student, send_to, student_first=student_first)
    if not phone or len(phone) < 10:
        logger.debug(
            "send_event_notification skipped: trigger=%s no valid phone for send_to=%s",
            trigger, send_to,
        )
        return False

    name = (getattr(student, "name", "") or "").strip()
    name_2 = name[-2:] if len(name) >= 2 else name  # 성(첫 글자) 제외 = 이름만
    name_3 = name  # 전체 이름 (하위 호환: 기존 #{학생이름3} 치환)
    academy_name = (getattr(tenant, "name", "") or "").strip()
    site_url = get_tenant_site_url(tenant) or ""

    # ── show_actual_time: ITEM_LIST 시간 필드를 실제 버튼 누른 시각으로 교체 ──
    if context and context.get("_actual_time") and getattr(config, "show_actual_time", False):
        context["시간"] = context["_actual_time"]

    # ── 통합 템플릿 모드: #{선생님메모} + 변수 replacements 빌드 ──
    if use_unified:
        # template.body = #{선생님메모}에 들어갈 안내 문구 (선생님 편집 가능)
        content_body = (content_template.body or "").strip()
        if trigger == "clinic_result_notification":
            if not (context or {}).get("_clinic_result"):
                logger.error("clinic result missing assessment tenant=%s", tenant.id)
                return False
        if trigger == "clinic_reservation_created" and (context or {}).get("_reservation_state"):
            from apps.domains.messaging.clinic_booking_notices import booking_notice_body

            content_body = booking_notice_body(content_body, context["_reservation_state"])

        # Solapi replacements: 선생님메모 + 학원이름 + 학생이름 + 도메인 변수 + 사이트링크
        replacements = build_unified_replacements(
            trigger=trigger,
            content_body=content_body,
            context=context or {},
            tenant_name=academy_name,
            student_name=name,
            site_url=site_url,
        )

        # Solapi 알림톡 본문 필드. 공급사 SMS fallback은 worker에서 비활성화한다.
        _enqueue_text = next(
            (r["value"] for r in replacements if r["key"] == "선생님메모"),
            content_body,
        )
        _alimtalk_tid = unified_tid

    else:
        # ── 개별 승인 템플릿 모드: owner exact trigger 템플릿만 사용 ──
        replacements = [
            {"key": "학원명", "value": academy_name},
            {"key": "학생이름", "value": name},
            {"key": "학생이름2", "value": name_2},
            {"key": "학생이름3", "value": name_3},
            {"key": "사이트링크", "value": site_url},
        ]
        for k, v in (context or {}).items():
            if k.startswith("_"):
                continue
            replacements.append({"key": k, "value": str(v)})

        # 메시지 본문 (템플릿 치환)
        text = (owner_template.body or "").strip()
        all_vars = {
            "학원명": academy_name, "학생이름": name, "학생이름2": name_2,
            "학생이름3": name_3, "사이트링크": site_url,
        }
        all_vars.update({k: str(v) for k, v in (context or {}).items() if not k.startswith("_")})
        for k, v in all_vars.items():
            text = text.replace(f"#{{{k}}}", v)

        _OPTIONAL_VARS = {"공지내용", "선생님메모", "내용"}
        remaining = re.findall(r"#\{([^}]+)\}", text)
        required_missing = [v for v in remaining if v not in _OPTIONAL_VARS]
        if required_missing:
            logger.error(
                "send_event_notification BLOCKED: trigger=%s template=%s required_vars missing: %s",
                trigger, owner_template.name, required_missing,
            )
            return False
        for opt in _OPTIONAL_VARS:
            text = text.replace(f"#{{{opt}}}", "")
        text = re.sub(r"\n{3,}", "\n\n", text).strip()

        _enqueue_text = text
        _alimtalk_tid = owner_solapi_template_id

    sender = ""

    # 멱등성 키
    student_id = getattr(student, "id", None) or getattr(student, "pk", None)
    domain_object_id = (context or {}).get("_domain_object_id", "")
    if not domain_object_id:
        from django.utils import timezone as _tz
        domain_object_id = _tz.localtime().strftime("%Y%m%d")
    stable_occurrence = f"{trigger}:{domain_object_id}"
    source_domain = (context or {}).get("_source_domain", "")
    source_use_case = (context or {}).get("_source_use_case", "")
    actor_id = (context or {}).get("_actor_id", "")

    # ── 발송 모드 결정: 자동발송은 알림톡 단일 경로만 사용한다. ──
    _can_alimtalk = bool(_alimtalk_tid)

    if not _can_alimtalk:
        logger.warning(
            "send_event_notification: trigger=%s tenant=%s no available alimtalk channel (mode=%s)",
            trigger, tenant.id, effective_mode,
        )
        return False

    target_type = send_to
    payload = {
        "tenant_id": owner_id,
        "to": phone,
        "text": _enqueue_text,
        "sender": sender,
        "message_mode": "alimtalk",
        "template_id": _alimtalk_tid,
        "alimtalk_replacements": replacements,
        "event_type": trigger,
        "target_type": target_type,
        "target_id": target_teacher.pk if target_teacher else student_id,
        "target_name": (target_teacher.name or "") if target_teacher else name,
        "source_tenant_id": tenant.id if int(tenant.id) != int(owner_id) else None,
        "occurrence_key": stable_occurrence,
        "source_domain": source_domain,
        "source_use_case": source_use_case,
        "domain_object_id": domain_object_id,
        "actor_id": actor_id,
    }
    if trigger == "clinic_reservation_created" and (context or {}).get("_booking_teacher_id"):
        payload["clinic_teacher_reference_id"] = context["_booking_teacher_id"]
    if trigger == "clinic_reminder" and (context or {}).get("_clinic_reminder_booking"):
        booking = context["_clinic_reminder_booking"]
        guard = {"booking": booking}
        if context.get("_clinic_reminder_until"):
            guard["until"] = context["_clinic_reminder_until"]
        payload["_clinic_reminder_guard"] = guard
        if context.get("_clinic_reminder_reissue"):
            payload["occurrence_key"] = f"{stable_occurrence}:{booking}"

    if send_at is not None:
        try:
            from apps.domains.messaging.scheduled import schedule_exact_notification_at

            schedule_exact_notification_at(
                tenant_id=tenant.id,
                trigger=trigger,
                send_at=send_at,
                payload=payload,
            )
            return True
        except Exception as exc:
            logger.exception(
                "send_event_notification exact scheduling failed: trigger=%s tenant=%s error=%s",
                trigger,
                tenant.id,
                exc,
            )
            return False

    delay_mode = (getattr(config, "delay_mode", "immediate") or "immediate").strip().lower()
    delay_value = getattr(config, "delay_value", None)
    if delay_mode not in ("immediate", "delay_minutes", "scheduled_hour"):
        logger.warning(
            "send_event_notification skipped: trigger=%s tenant=%s invalid delay_mode=%r",
            trigger, tenant.id, delay_mode,
        )
        return False
    if delay_mode in ("delay_minutes", "scheduled_hour"):
        if delay_value is None:
            logger.warning(
                "send_event_notification skipped: trigger=%s tenant=%s delay_mode=%s without delay_value",
                trigger, tenant.id, delay_mode,
            )
            return False
        try:
            delay_value = int(delay_value)
        except (TypeError, ValueError):
            logger.warning(
                "send_event_notification skipped: trigger=%s tenant=%s invalid delay_value=%r",
                trigger, tenant.id, delay_value,
            )
            return False
        if delay_mode == "delay_minutes" and delay_value < 0:
            logger.warning(
                "send_event_notification skipped: trigger=%s tenant=%s invalid delay_minutes=%s",
                trigger, tenant.id, delay_value,
            )
            return False
        if delay_mode == "scheduled_hour" and not 0 <= delay_value <= 23:
            logger.warning(
                "send_event_notification skipped: trigger=%s tenant=%s invalid scheduled_hour=%s",
                trigger, tenant.id, delay_value,
            )
            return False
        try:
            from apps.domains.messaging.scheduled import schedule_notification
            schedule_notification(
                tenant_id=tenant.id,
                trigger=trigger,
                delay_mode=delay_mode,
                delay_value=delay_value,
                payload=payload,
            )
            return True
        except Exception as exc:
            logger.exception(
                "send_event_notification schedule failed: trigger=%s tenant=%s delay_mode=%s error=%s",
                trigger, tenant.id, delay_mode, exc,
            )
            return False

    try:
        from apps.domains.messaging.models import ScheduledNotification
        from apps.domains.messaging.scheduled import dispatch_notification_now

        notification = dispatch_notification_now(
            tenant_id=tenant.id,
            trigger=trigger,
            payload=payload,
        )
        return notification.status in {
            ScheduledNotification.Status.SENT,
            ScheduledNotification.Status.PENDING,
        }
    except MessagingPolicyError as exc:
        logger.info(
            "send_event_notification policy error: trigger=%s tenant=%s mode=alimtalk reason=%s",
            trigger, tenant.id, exc.reason,
        )
    except Exception as exc:
        logger.exception(
            "send_event_notification failed: trigger=%s tenant=%s mode=alimtalk error=%s",
            trigger, tenant.id, exc,
        )
    return False
