# apps/support/messaging/services/registration_service.py
"""
가입/승인 알림 발송 — send_welcome_messages, send_registration_approved_messages
"""

import logging

from apps.core.services.jsw_academy import jsw_enabled
from apps.shared.utils.student_contact import contact_phone, student_contact_phone

logger = logging.getLogger(__name__)


# 가입 승인 알림톡용 플레이스홀더
REGISTRATION_APPROVED_NOTICE = "접속해서 ID·비밀번호를 변경할 수 있습니다."


def _dispatch_registration_durably(
    *,
    business_tenant_id: int,
    trigger: str,
    first_enrollment_since=None,
    admitted_outboxes=None,
    domain_object_id=None,
    **payload,
) -> bool:
    from apps.domains.messaging.models import ScheduledNotification
    from apps.domains.messaging.scheduled import (
        MessagingHourlyQuotaExceeded,
        dispatch_notification_now,
    )

    try:
        if first_enrollment_since is not None:
            # Student/account locks in dispatch_pending_account_notice serialize
            # retries. Reuse durable admission even for historical partial pairs;
            # a provider-accepted or uncertain send must never be repeated here.
            existing = ScheduledNotification.objects.filter(
                tenant_id=business_tenant_id,
                trigger=trigger,
                payload__target_id=payload.get("target_id"),
                created_at__gte=first_enrollment_since,
            ).order_by("created_at").first()
            if existing is not None:
                if admitted_outboxes is not None:
                    admitted_outboxes.append(existing)
                return existing.status in {
                    ScheduledNotification.Status.SENT,
                    ScheduledNotification.Status.PENDING,
                    ScheduledNotification.Status.DISPATCHING,
                }
        if domain_object_id:
            payload["domain_object_id"] = domain_object_id
        notification = dispatch_notification_now(
            tenant_id=business_tenant_id,
            trigger=trigger,
            payload=payload,
        )
        if admitted_outboxes is not None:
            admitted_outboxes.append(notification)
    except MessagingHourlyQuotaExceeded:
        logger.warning(
            "registration notification quota exceeded: tenant=%s trigger=%s",
            business_tenant_id,
            trigger,
        )
        return False
    except Exception:
        logger.exception(
            "registration notification outbox failed: tenant=%s trigger=%s",
            business_tenant_id,
            trigger,
        )
        return False
    return notification.status in {
        ScheduledNotification.Status.SENT,
        ScheduledNotification.Status.PENDING,
    }


def _student_account_target_id(student) -> str:
    student_pk = getattr(student, "id", None) or getattr(student, "pk", None)
    if student_pk:
        return f"student:{int(student_pk)}"
    return (getattr(student, "ps_number", "") or "").strip()


def _parent_account_target_id(student, parent_phone: str) -> str:
    student_pk = getattr(student, "id", None) or getattr(student, "pk", None)
    if student_pk:
        return f"parent:{int(student_pk)}"
    fallback = (getattr(student, "ps_number", "") or "").strip()
    return f"parent:{fallback}" if fallback else "parent"


def _account_target_id_from_pk(student_pk: int | None, fallback: str, *, parent_phone: str = "") -> str:
    if student_pk:
        if parent_phone:
            return f"parent:{int(student_pk)}"
        return f"student:{int(student_pk)}"
    return f"parent:{fallback}" if parent_phone else fallback


def _same_recipient(left: str, right: str) -> bool:
    left_norm = (left or "").replace("-", "").strip()
    right_norm = (right or "").replace("-", "").strip()
    return bool(left_norm and right_norm and left_norm == right_norm)


def send_welcome_messages(
    *,
    created_students: list,
    student_password: str,
    student_password_by_id: dict[int, str] | None = None,
    parent_password_by_phone: dict = None,
    site_url: str = "",
    origin_type: str = "student_account",
    origin_id: str = "",
    first_enrollment_since=None,
    recipient_roles=None,
    admitted_outboxes=None,
    domain_object_id: str | None = None,
):
    """
    가입 안내 알림톡 일괄 발송 (학생 + 학부모).

    셀프가입 승인과 동일한 솔라피 승인 템플릿 사용:
    - 학생: registration_approved_student (#{학생이름}, #{학생아이디}, #{학생비밀번호}, #{사이트링크}, #{비밀번호안내})
    - 학부모: registration_approved_parent (위 + #{학부모아이디}, #{학부모비밀번호})
    """
    from .url_helpers import get_tenant_site_url

    parent_password_by_phone = parent_password_by_phone or {}
    student_password_by_id = student_password_by_id or {}
    sent = 0

    if not created_students:
        return {"status": "skip", "enqueued": 0}

    from apps.domains.messaging.policy import MessagingPolicyError, get_owner_tenant_id

    tenant_id = getattr(created_students[0], "tenant_id", None)
    student_first = jsw_enabled(getattr(created_students[0], "tenant", None))
    if recipient_roles is None:
        recipient_roles = ("student",) if student_first else ("student", "parent")

    # site_url이 비어 있으면 테넌트의 primary domain에서 자동 파생
    if not site_url:
        tenant_obj = getattr(created_students[0], "tenant", None)
        if tenant_obj is None and tenant_id:
            try:
                from apps.core.models import Tenant
                tenant_obj = Tenant.objects.get(pk=tenant_id)
            except Exception:
                tenant_obj = None
        site_url = get_tenant_site_url(tenant_obj)
    if not tenant_id:
        logger.warning("send_welcome: no tenant_id, skip")
        return {"status": "skip", "enqueued": 0}

    owner_id = get_owner_tenant_id()
    notice = REGISTRATION_APPROVED_NOTICE

    # 셀프가입 승인과 동일한 템플릿 resolve (학생용, 학부모용 각각)
    def _resolve(trigger: str):
        from apps.domains.messaging.selectors import get_auto_send_config
        config = get_auto_send_config(owner_id, trigger)
        # registration_approved_* is SYSTEM_AUTO.  A stale legacy enabled=False
        # row must not suppress the required first-enrollment account notice.
        if config and config.template:
            t = config.template
            if t.tenant_id != owner_id:
                logger.error(
                    "send_welcome: owner template tenant mismatch trigger=%s owner=%s template_tenant=%s",
                    trigger,
                    owner_id,
                    t.tenant_id,
                )
                return None, None
            sid = (t.solapi_template_id or "").strip()
            if sid and t.solapi_status == "APPROVED":
                return t, sid
        return None, None

    tmpl_student, sid_student = _resolve("registration_approved_student")
    tmpl_parent, sid_parent = _resolve("registration_approved_parent")

    if not tmpl_student and not tmpl_parent:
        for student in created_students:
            logger.info("send_welcome (stub) student=%s", getattr(student, "name", ""))
        return {"status": "stub", "logged": len(created_students)}

    for student in created_students:
        name = (getattr(student, "name", "") or "").strip()
        ps_number = (getattr(student, "ps_number", "") or "").strip()
        phone = student_contact_phone(student, "student", student_first=student_first)
        parent_phone = student_contact_phone(student, "parent")
        same_recipient = _same_recipient(phone, parent_phone)
        password_for_student = student_password_by_id.get(
            getattr(student, "id", None),
            student_password,
        )

        # 학생용 — registration_approved_student 템플릿
        if ("student" in recipient_roles and phone and len(phone) >= 10 and tmpl_student and sid_student
                and (not same_recipient or "parent" not in recipient_roles)):
            replacements = {
                "학생이름": name,
                "학생아이디": ps_number,
                "학생비밀번호": password_for_student,
                "사이트링크": site_url,
                "비밀번호안내": notice,
            }
            body = (tmpl_student.body or "").strip()
            text = body
            for k, v in replacements.items():
                text = text.replace(f"#{{{k}}}", v)
            try:
                ok = _dispatch_registration_durably(
                    business_tenant_id=tenant_id,
                    trigger="registration_approved_student",
                    first_enrollment_since=first_enrollment_since,
                    admitted_outboxes=admitted_outboxes,
                    domain_object_id=domain_object_id,
                    tenant_id=owner_id,
                    to=phone,
                    text=text,
                    message_mode="alimtalk",
                    template_id=sid_student,
                    alimtalk_replacements=[{"key": k, "value": v} for k, v in replacements.items()],
                    event_type="registration_approved_student",
                    target_type="account",
                    target_id=_student_account_target_id(student),
                    target_name=name,
                    source_tenant_id=tenant_id,
                    source_domain="students",
                    source_use_case="students.welcome.student",
                    origin_type=origin_type,
                    origin_id=origin_id or str(getattr(student, "id", "") or ""),
                )
            except MessagingPolicyError:
                logger.info("send_welcome student skipped (policy: tenant_id=%s)", tenant_id)
                ok = False
            if ok:
                sent += 1

        # 학부모용 — registration_approved_parent 템플릿
        if "parent" in recipient_roles and parent_phone and len(parent_phone) >= 10 and tmpl_parent and sid_parent:
            pwd = parent_password_by_phone.get(parent_phone) or parent_password_by_phone.get(student.parent_phone)
            if not pwd:
                logger.error(
                    "send_welcome_messages SKIP parent: phone=%s no password in mapping, refusing to send with empty/default password",
                    parent_phone[:4] + "****",
                )
                continue
            replacements = {
                "학생이름": name,
                "학생아이디": ps_number,
                "학생비밀번호": password_for_student,
                "학부모아이디": parent_phone,
                "학부모비밀번호": pwd,
                "사이트링크": site_url,
                "비밀번호안내": notice,
            }
            body = (tmpl_parent.body or "").strip()
            text = body
            for k, v in replacements.items():
                text = text.replace(f"#{{{k}}}", v)
            try:
                ok = _dispatch_registration_durably(
                    business_tenant_id=tenant_id,
                    trigger="registration_approved_parent",
                    first_enrollment_since=first_enrollment_since,
                    admitted_outboxes=admitted_outboxes,
                    domain_object_id=domain_object_id,
                    tenant_id=owner_id,
                    to=parent_phone,
                    text=text,
                    message_mode="alimtalk",
                    template_id=sid_parent,
                    alimtalk_replacements=[{"key": k, "value": v} for k, v in replacements.items()],
                    event_type="registration_approved_parent",
                    target_type="account",
                    target_id=_parent_account_target_id(student, parent_phone),
                    target_name=name,
                    source_tenant_id=tenant_id,
                    source_domain="students",
                    source_use_case="students.welcome.parent",
                    origin_type=origin_type,
                    origin_id=origin_id or str(getattr(student, "id", "") or ""),
                )
            except MessagingPolicyError:
                logger.info("send_welcome parent skipped (policy: tenant_id=%s)", tenant_id)
                ok = False
            if ok:
                sent += 1

    return {"status": "enqueued", "enqueued": sent}


def send_registration_approved_messages(
    *,
    tenant_id: int,
    site_url: str,
    student_name: str,
    student_phone: str,
    student_id: str,
    student_password: str,
    parent_phone: str,
    parent_password: str,
    student_pk: int | None = None,
) -> dict:
    """
    가입 신청 승인 시 학생·학부모에게 공용 알림톡 발송.

    - 학생용: 트리거 registration_approved_student 템플릿 사용
      플레이스홀더: #{학생이름}, #{학생아이디}, #{학생비밀번호}, #{사이트링크}, #{비밀번호안내}
    - 학부모용: 트리거 registration_approved_parent 템플릿 사용
      플레이스홀더: #{학부모아이디}, #{학부모비밀번호}, #{학생이름}, #{학생아이디}, #{학생비밀번호}, #{사이트링크}, #{비밀번호안내}

    설정이 없거나 비활성화면 발송하지 않음.
    """
    from apps.domains.messaging.selectors import get_auto_send_config
    from apps.domains.messaging.policy import MessagingPolicyError

    sent = 0
    student_phone = contact_phone(student_phone)
    parent_phone = contact_phone(parent_phone)
    same_recipient = _same_recipient(student_phone, parent_phone)
    site_url = (site_url or "").strip()
    notice = REGISTRATION_APPROVED_NOTICE

    def _resolve_template(trigger: str):
        """오너 테넌트의 exact trigger 승인 템플릿만 사용. fallback 없음."""
        from apps.domains.messaging.policy import get_owner_tenant_id
        owner_id = get_owner_tenant_id()
        config = get_auto_send_config(owner_id, trigger)
        if config and config.enabled and config.template:
            t = config.template
            if t.tenant_id != owner_id:
                logger.error(
                    "registration approval: owner template tenant mismatch trigger=%s owner=%s template_tenant=%s",
                    trigger,
                    owner_id,
                    t.tenant_id,
                )
                return None, None, "alimtalk"
            solapi_id = (t.solapi_template_id or "").strip()
            if solapi_id and t.solapi_status == "APPROVED":
                return t, solapi_id, "alimtalk"
        return None, None, "alimtalk"

    replacements_base = {
        "학생이름": student_name or "",
        "학생아이디": student_id or "",
        "학생비밀번호": student_password or "",
        "사이트링크": site_url,
        "비밀번호안내": notice,
    }

    # 학생용
    if student_phone and len(student_phone) >= 10 and not same_recipient:
        tmpl, solapi_id, mode = _resolve_template("registration_approved_student")
        if tmpl:
            body = (tmpl.body or "").strip()
            text = body
            for k, v in replacements_base.items():
                text = text.replace(f"#{{{k}}}", v)
            # subject를 text에 합치지 않음 — 카카오 알림톡은 body만 검증, subject 합치면 3034 불일치

            alimtalk_replacements = None
            template_id_solapi = None
            if solapi_id:
                template_id_solapi = solapi_id
                alimtalk_replacements = [{"key": k, "value": v} for k, v in replacements_base.items()]
            try:
                from apps.domains.messaging.policy import get_owner_tenant_id as _owner
                if _dispatch_registration_durably(
                    business_tenant_id=tenant_id,
                    trigger="registration_approved_student",
                    tenant_id=_owner(),
                    to=student_phone,
                    text=text,
                    message_mode="alimtalk",
                    template_id=template_id_solapi,
                    alimtalk_replacements=alimtalk_replacements,
                    event_type="registration_approved_student",
                    target_type="account",
                    target_id=_account_target_id_from_pk(student_pk, student_id),
                    target_name=student_name,
                    source_tenant_id=tenant_id,
                    source_domain="students",
                    source_use_case="students.registration_approved.student",
                ):
                    sent += 1
            except MessagingPolicyError:
                logger.info("send_registration_approved student skipped (policy: tenant_id=%s)", tenant_id)
        else:
            logger.warning(
                "send_registration_approved student: no template found (tenant_id=%s, trigger=registration_approved_student)",
                tenant_id,
            )

    # 학부모용
    if parent_phone and len(parent_phone) >= 10:
        tmpl, solapi_id, mode = _resolve_template("registration_approved_parent")
        if tmpl:
            parent_id_display = parent_phone
            parent_replacements = {
                **replacements_base,
                "학부모아이디": parent_id_display,
                "학부모비밀번호": parent_password or "",
            }
            body = (tmpl.body or "").strip()
            text = body
            for k, v in parent_replacements.items():
                text = text.replace(f"#{{{k}}}", v)
            # subject를 text에 합치지 않음 — 카카오 알림톡은 body만 검증

            alimtalk_replacements = None
            template_id_solapi = None
            if solapi_id:
                template_id_solapi = solapi_id
                alimtalk_replacements = [{"key": k, "value": v} for k, v in parent_replacements.items()]
            try:
                from apps.domains.messaging.policy import get_owner_tenant_id as _owner
                if _dispatch_registration_durably(
                    business_tenant_id=tenant_id,
                    trigger="registration_approved_parent",
                    tenant_id=_owner(),
                    to=parent_phone,
                    text=text,
                    message_mode="alimtalk",
                    template_id=template_id_solapi,
                    alimtalk_replacements=alimtalk_replacements,
                    event_type="registration_approved_parent",
                    target_type="account",
                    target_id=_account_target_id_from_pk(
                        student_pk,
                        parent_id_display,
                        parent_phone=parent_phone,
                    ),
                    target_name=student_name,
                    source_tenant_id=tenant_id,
                    source_domain="students",
                    source_use_case="students.registration_approved.parent",
                ):
                    sent += 1
            except MessagingPolicyError:
                logger.info("send_registration_approved parent skipped (policy: tenant_id=%s)", tenant_id)
        else:
            logger.warning(
                "send_registration_approved parent: no template found (tenant_id=%s, trigger=registration_approved_parent)",
                tenant_id,
            )

    if sent:
        return {"status": "enqueued", "enqueued": sent}
    return {"status": "skip", "enqueued": 0}
