"""Server-owned student and term context for manual school report Alimtalk."""

import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError as DomainError
from django.core.validators import DomainNameValidator
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.domains.messaging import school_report_card
from apps.domains.messaging.alimtalk_content_builders import (
    TEMPLATE_TYPE_TO_SOLAPI_ID, TYPE_SCORE, build_manual_replacements,
    get_solapi_template_id, render_alimtalk_preview_text,
)
from apps.domains.messaging.models import AutoSendConfig, ScheduledNotification
from apps.domains.messaging.permissions import can_send_messages
from apps.domains.messaging.policy import (
    SCHOOL_REPORT_MEMO, SCHOOL_REPORT_REQUEST_TRIGGER,
    get_owner_tenant_id,
    is_event_dry_run,
    is_messaging_disabled,
    is_messaging_restricted,
    is_messaging_runtime_held,
    resolve_kakao_channel,
)
from apps.domains.messaging.selectors import get_auto_send_config
from apps.domains.messaging.services.recipients import resolve_student_message_recipients
from apps.domains.messaging.tenant_channels import TenantAlimtalkRouteError, resolve_alimtalk_delivery_route
from apps.support.messaging.class_guide_envelopes import guide_envelope
from apps.support.results.school_reports import SchoolReportTerm, missing_student_accounts


TERM_VARIABLES = frozenset({"학년도", "학기", "시험회차", "시험명"})
ALLOWED_VARIABLES = TERM_VARIABLES | {"학원명", "학생이름", "학생이름2", "사이트링크"}


def _primary_host(tenant):
    host = tenant.domains.filter(is_primary=True, is_active=True).values_list("host", flat=True).first()
    if not host:
        return None
    try:
        DomainNameValidator()(host)
    except DomainError:
        return None
    return host


def _term_url(host, term):
    return f"https://{host}/student/submit/school-report?{urlencode(term.as_dict())}"


def school_report_alimtalk_template(tenant):
    owner_id = get_owner_tenant_id()
    if (
        is_messaging_disabled(tenant.id) or is_messaging_restricted(tenant.id)
        or is_messaging_runtime_held(owner_id) or is_event_dry_run(SCHOOL_REPORT_REQUEST_TRIGGER)
    ):
        return None
    tenant_config = get_auto_send_config(tenant.id, SCHOOL_REPORT_REQUEST_TRIGGER)
    if not tenant_config or tenant_config.message_mode != "alimtalk":
        return None
    if tenant_config.template_id and tenant_config.template.tenant_id != tenant.id:
        return None
    owner_config = tenant_config if tenant.id == owner_id else get_auto_send_config(owner_id, SCHOOL_REPORT_REQUEST_TRIGGER)
    template = owner_config.template if owner_config else None
    if not template or template.tenant_id != owner_id or template.solapi_status != "APPROVED":
        return None
    sid = (template.solapi_template_id or "").strip()
    body = (template.body or "").strip()
    variables = set(re.findall(r"#\{([^}]+)\}", body))
    if (
        not sid or sid in TEMPLATE_TYPE_TO_SOLAPI_ID.values() or not body
        or not variables <= ALLOWED_VARIABLES
        or ("사이트링크" not in variables and not school_report_card.matches_template(template))
        or not ("시험명" in variables or {"학년도", "학기", "시험회차"} <= variables)
        or AutoSendConfig.objects.filter(tenant_id=owner_id, template__solapi_template_id=sid)
        .exclude(trigger=SCHOOL_REPORT_REQUEST_TRIGGER).exists()
    ):
        return None
    # Only the Academy owner binds this dedicated approved template; a tenant
    # config does not substitute another template or another recipient channel.
    if not (
        settings.SOLAPI_API_KEY and settings.SOLAPI_API_SECRET and settings.SOLAPI_SENDER
        and _primary_host(tenant)
    ):
        return None
    common_channel = resolve_kakao_channel(owner_id).get("pf_id") or ""
    try:
        resolve_alimtalk_delivery_route(
            source_tenant_id=tenant.id,
            common_channel_id=common_channel,
            common_template_id=sid,
        )
    except TenantAlimtalkRouteError:
        return None
    return template


def school_report_alimtalk_available(request, tenant):
    return can_send_messages(request, tenant) and school_report_alimtalk_template(tenant) is not None


def requested_today(tenant, term, student_ids):
    """Return latest KST-day admissions for this roster, including pending dispatch."""
    selected = {str(pk) for pk in student_ids}
    if not selected:
        return {}
    today = timezone.now().astimezone(ZoneInfo("Asia/Seoul")).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = ScheduledNotification.objects.filter(
        tenant=tenant, trigger=SCHOOL_REPORT_REQUEST_TRIGGER, origin_type=SCHOOL_REPORT_REQUEST_TRIGGER,
        origin_id=f"{term.academic_year}:{term.semester}:{term.exam_round}", created_at__gte=today,
        payload__target_type="student",
    ).exclude(status=ScheduledNotification.Status.CANCELLED).order_by("pk")
    return {str(pk): row_id for pk, row_id in rows.values_list("payload__target_id", "id") if str(pk) in selected}


def memo_route(tenant):
    """The explicit teacher note uses only the approved grade notice envelope."""
    sid, _, route, reason = guide_envelope(tenant, "grades", TYPE_SCORE, SCHOOL_REPORT_MEMO)
    if reason or not sid or sid != get_solapi_template_id(SCHOOL_REPORT_MEMO):
        return None
    return [sid, *route]


def validate_memo(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 800:
        raise ValueError("성적표 제출 안내 문구를 1~800자로 입력해 주세요.")
    if re.search(r"#\{|://|www\.|(?:^|[^\w])[\w-]+\.[a-z]{2,}\b|[\x00-\x08\x0b-\x1f\x7f]", value, re.I):
        raise ValueError("링크나 변수 없이 문구만 입력해 주세요. 제출 링크는 자동으로 붙습니다.")
    return value.strip()


def _render_memo(tenant, student_name, context, memo):
    replacements = build_manual_replacements(
        TYPE_SCORE, memo, {"강의명": "학교 성적표 취합", "차시명": context["시험명"]},
        tenant.name.strip(), student_name, context["사이트링크"], literal_body=True,
    )
    text = render_alimtalk_preview_text(TYPE_SCORE, replacements)
    if len(text) > 1000:
        raise ValueError("이름과 제출 링크를 포함한 안내가 1,000자를 넘습니다. 문구를 줄여 주세요.")
    return replacements, text


def prepare_memo_preview(tenant, source, context, preview):
    route = memo_route(tenant)
    if not route:
        raise ValueError("직접 작성용 성적표 안내 양식을 사용할 수 없습니다. 발송 설정을 확인해 주세요.")
    if source.get("photo_link") is True:
        from apps.support.messaging.report_photo_delivery import preview_url
        context = {**context, "사이트링크": preview_url(_primary_host(tenant))}
    source["memo_route"] = route
    source["request_template_id"] = preview["solapi_template_id"]
    preview["solapi_template_id"] = route[0]
    for recipient in preview["recipients"]:
        replacements, text = _render_memo(tenant, recipient["student_name"], context, source["teacher_memo"])
        if source.get("photo_link") and len(text) + 43 - len("PERSONAL-LINK") > 1000:
            raise ValueError("개인 제출 링크를 포함한 안내가 1,000자를 넘습니다. 문구를 줄여 주세요.")
        recipient.update(alimtalk_replacements=replacements, message_body=text, full_message_body=text)


def parse_term(values):
    if values.get("require_evidence", False) is not False and values.get("photo_link") is not True:
        raise ValueError("성적표 원본 필수 요청은 앱 알림을 이용해 주세요.")
    year = values.get("academic_year")
    semester = values.get("semester")
    exam_round = values.get("exam_round")
    if (
        values.get("source", "school_exam") != "school_exam" or "exam_month" in values
        or type(year) is not int or not 2000 <= year <= 2100
        or type(semester) is not int or semester not in (1, 2)
        or exam_round not in ("first", "second")
    ):
        raise ValueError("학년도, 학기, 시험 회차를 다시 선택해 주세요.")
    return SchoolReportTerm(year, semester, exam_round)


def _term_context(term, host):
    round_name = "중간고사" if term.exam_round == "first" else "기말고사"
    return {
        "학년도": term.academic_year,
        "학기": term.semester,
        "시험회차": round_name,
        "시험명": f"{term.academic_year}학년도 {term.semester}학기 {round_name}",
        "사이트링크": _term_url(host, term),
    }


def school_report_preview_context(tenant, source):
    term = parse_term(source)
    if source.get("photo_link") is True and source.get("type") != SCHOOL_REPORT_MEMO:
        raise ValueError("사진 제출용 안내 문구를 확인해 주세요.")
    student_ids = source.get("student_ids")
    if (
        not isinstance(student_ids, list) or not 1 <= len(student_ids) <= 100
        or any(type(student_id) is not int or not 1 <= student_id <= 2**63 - 1 for student_id in student_ids)
    ):
        raise ValueError("요청 대상은 1~100명의 학생을 선택해 주세요.")
    student_ids = list(dict.fromkeys(student_ids))
    eligible = missing_student_accounts(tenant, term, student_ids, photo_only=source.get("photo_link") is True)
    if len(eligible) != len(student_ids):
        raise ValueError("제출 상태와 학생 계정·전화번호가 바뀌었는지 확인하고 다시 선택해 주세요.")
    primary_host = _primary_host(tenant)
    if not primary_host:
        raise ValueError("학생 앱 주소를 확인할 수 없습니다.")
    return term, student_ids, _term_context(term, primary_host)


def school_report_confirmation_valid(tenant, payload):
    source = payload.get("school_report_source")
    if (
        not isinstance(source, dict) or payload.get("send_to") != "student"
        or payload.get("notification_type") != SCHOOL_REPORT_REQUEST_TRIGGER
        or payload.get("message_mode") != "alimtalk"
    ):
        return False
    template = school_report_alimtalk_template(tenant)
    has_memo = "teacher_memo" in source
    original_sid = source.get("request_template_id") if has_memo else payload.get("solapi_template_id")
    if (
        not template
        or template.solapi_template_id.strip() != original_sid
        or template.body.strip() != payload.get("message_template_body")
    ):
        return False
    try:
        term = parse_term(source)
        host = _primary_host(tenant)
        if not host:
            return False
        context = _term_context(term, host)
        photo_only = source.get("photo_link") is True
        if photo_only:
            if not has_memo:
                return False
            from apps.support.messaging.report_photo_delivery import preview_url
            context["사이트링크"] = preview_url(host)
        url = context["사이트링크"]
        if has_memo:
            memo = validate_memo(source["teacher_memo"])
            route = memo_route(tenant)
            if not route or source.get("memo_route") != route or payload.get("solapi_template_id") != route[0]:
                return False
        for recipient in payload["recipients"]:
            replacements = recipient["alimtalk_replacements"]
            variables = {item["key"]: item["value"] for item in replacements}
            if has_memo:
                expected, body = _render_memo(tenant, recipient["student_name"], context, memo)
                if replacements != expected or recipient["message_body"] != body:
                    return False
                continue
            if school_report_card.matches_template(template):
                expected, body, _ = school_report_card.render(
                    tenant.name.strip(), recipient["student_name"], context["시험명"], url,
                )
                if len(replacements) != len(expected) or variables != expected or recipient["message_body"] != body:
                    return False
            elif variables.get("사이트링크") != url:
                return False
        selected = {
            row["student_id"]: (row["phone_raw"], row["student_name"])
            for row in payload["recipients"]
        }
        eligible = missing_student_accounts(tenant, term, list(selected), lock=True, photo_only=photo_only)
        if "prior_admissions" in source and source["prior_admissions"] != requested_today(tenant, term, selected):
            return False
    except (KeyError, TypeError, ValueError, ValidationError):
        return False
    actual = {
        row.student_id: (row.phone, row.student_name)
        for row in resolve_student_message_recipients(tenant, list(eligible), send_to="student")
    }
    return bool(selected) and actual == selected
