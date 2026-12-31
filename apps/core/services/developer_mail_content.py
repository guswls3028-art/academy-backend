"""Read only the matching platform inbox originals, never a public tenant board."""
import base64
import json
import re
import unicodedata
from html import unescape

from django.conf import settings
from django.core.exceptions import SuspiciousOperation
from django.utils import timezone
from django.utils.html import strip_tags

from apps.core.models import LandingConsultRequest, OpsAuditLog
from apps.domains.community.models import PostEntity, PostReply, platform_support_q, support_kind_for_post
from apps.domains.community.models.post import LANDING_DESIGN_TITLE_PREFIX, support_subject

# Leave room in Run Command output for encryption, counters and command startup.
CONTENT_BYTES = 14_000
CONTACT = {"contact": "promo-contact", "demo": "promo-demo"}
TICKETS = {"bug", "feedback", "design"}
MESSAGING_STATES = {
    "balance_unavailable": "알림톡 잔액 조회에 실패했습니다. 공급사 연결을 확인해 주세요.",
    "failed": "잔액 부족으로 알림톡 접수가 거절됐습니다. 충전 상태와 발송 내역을 확인해 주세요.",
    "retryable_failed": "잔액 부족으로 알림톡 발송에 실패했습니다.",
    "ambiguous": "발송 결과가 불확실합니다. 중복 전송을 막기 위해 공급사 결과부터 확인해 주세요.",
    "worker_dependency_failure": "발송 프로그램의 필수 구성 요소를 불러오지 못했습니다.",
    "messaging_queue_ack_failed": "전송 작업의 완료 기록에 실패했습니다.",
    "observer_delivery_retry_failed": "여러 알림톡 참관 사본이 발송되지 않아 재시도 중입니다. 발송 기록을 확인해 주세요.",
    "class_attendance_admission_failed": "출석 알림 예약에 실패했습니다.",
}
CODE_LABEL = (
    r"(?:인증|보안|확인|일회용)\s*(?:번호|코드)|(?<![a-z])(?:otp|pin)(?:[ _-]?(?:번호|코드|code))?"
    r"|(?:verification|security|auth|one[_ -]?time|reset)[_ -]?code"
)
SECRET_LABEL = (
    r"(?:임시\s*)?(?:비밀\s*번호|비번|패스워드|암호)"
    r"|pass(?:word|code)(?:[_ -]?confirm(?:ation)?)?|(?<![a-z])pwd?"
    rf"|{CODE_LABEL}|토큰|(?:(?:access|refresh|reset|id)[_ -]?)?token"
    r"|api[_ -]?key|authorization|sessionid|(?:client[_ -]?)?secret|(?:x-amz-)?signature"
)
CREDENTIAL = re.compile(
    # A pasted standalone code, or one before its label. Don't eat the end of a phone number.
    r"(?m:^[^\S\n]*\d{6}[^\S\n]*$)"
    rf"|(?<![\d.-])(?<!\d )\d{{4,8}}(?=(?:[이가은는](?:\([이가은는]\))?\s*|\s+(?:is (?:your )?)?)(?:{CODE_LABEL}))"
    rf"|(?:\[?(?:{SECRET_LABEL})"
    # Treat a field qualifier and its Korean particle as part of the label, not as the secret.
    r"(?:\s*(?:확인(?:\s*용)?(?:\s*입력)?(?:\s*(?:란|칸|값))?|입력\s*(?:란|칸|값)))?"
    r"""(?:["'\]]|\s*(?:에는|에서|으로|[은는이가을를에]))?"""
    r"(?:\s*\((?:\d{1,2}\s*자리|임시|otp|인증\s*(?:번호|코드))\)[은는이가]?|\s+\d{1,2}\s*자리)?"
    r"(?:(?:\s*입니다|\s+is|\s*다음과\s*같(?:습니다|아요))\.?(?=\s|[:=]))?"
    # A phone specified as the delivery destination isn't the credential.
    r"(?!\s*(?:[:=]\s*)?01\d[ .-]?\d{3,4}[ .-]?\d{4}(?:\(으\)|으)?로\s*"
    r"(?:발송|전송|보내|수신|받|오지|왔|안\s*(?:오|와)))"
    # Preserve normal support questions about a password or a missing code.
    rf"(?:\s*[:=]\s*|\s+(?:is\s+)?(?!(?:{SECRET_LABEL})[은는이가을를]?[:=\s])"
    r"(?!(?:변경|찾|재설정|오류|문의|확인|입력|발급|발송|전송|미?수신"
    r"|어떻게|안|오지|못|잊|맞나요|틀|\d{1,2}\s*자리|reset\b|change\b)[가-힣]*(?:\s|[.?!]|$))"
    r"""|(?=[\d"'‘“(\[])(?!\d[a-z0-9._%+-]*@))"""
    r"(?:(?:bearer|basic)\s+)?|(?:bearer|basic)\s+)"
    r"""(?:"[^"]*"|'[^']*'|“[^”]*”|‘[^’]*’|\[[^\]]*\]"""
    r"|\d{2,4}\s+\d{3,4}(?:\s+\d{4})?(?!\d)|\d(?:\s+\d){3,7}(?!\d)|\d{2}(?:\s+\d{2}){1,3}(?!\d)"
    r"""|\d{4,8}(?=\s*[,}])|(?:\([^\n)]*\)|[^\s()])+)"""
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    # Pasted connection strings can omit the scheme. Don't treat their passwords as addresses.
    r"|(?<![\w.-])[a-z0-9_.-]{1,64}:[^\s/@]+@[a-z0-9.-]+:\d+"
    r"|/(?:reset[-_]?password|password[-_/]?reset|reset|verify|magic[-_]?link)/[^\s<>]+",
    re.I,
)
LINK_OR_EMAIL = re.compile(
    # Keep an address as a unit so neither its local part nor its domain is treated as a link.
    r"(?P<email>(?<![a-z0-9._%+-])[a-z0-9._%+-]{1,128}@[a-z0-9.-]+\.[a-z]{2,63}(?![a-z0-9/?#-]))"
    r"|(?:[a-z]{1,16}://|www\.)[^\s<>]+"
    r"|(?<![\w.-])(?:[\w-]{1,63}\.)+[a-z]{2,63}(?![a-z0-9-])(?:[/?#]\S*)?",
    re.I,
)


def plain(value, *, html=False):
    value = str(value or "")
    if html:
        try:
            value = unescape(strip_tags(re.sub(r"(?i)<(?:br\s*/?|/p|/div|/li)>", "\n", value)))
        except SuspiciousOperation:
            return "(서식을 변환할 수 없어 운영함에서 확인이 필요합니다.)"
    value = unicodedata.normalize("NFKC", value)
    value = "".join(c for c in value.replace("\t", " ") if c == "\n" or not unicodedata.category(c).startswith("C"))
    value = CREDENTIAL.sub("[가림]", value)
    value = LINK_OR_EMAIL.sub(lambda match: match["email"] or "[가림]", value)
    return value.replace("<", "〈").replace(">", "〉").strip()


def consult_body(lead):
    """Only submitted contact fields from a consented platform inquiry, never account data."""
    name = " ".join(plain(lead.name).split())
    phone = " ".join(plain(lead.phone).split())
    return f"신청자  {name}\n연락처  {phone}\n{plain(lead.message) or '(작성한 본문 없음)'}"


def _reference(event):
    if event.kind == "unanswered_inbox":
        context = event.alert_context or {}
        source = context.get("source")
        kind = {"support": "support", "promo-contact": "contact", "promo-demo": "demo"}.get(source)
        return kind, str(context.get("inbox_id")), event.tenant_id
    return event.kind, event.key, event.tenant_id


def _alert(event):
    context = event.alert_context or {}
    if event.kind == "messaging_delivery_health":
        if "balance" in context:
            return (event.created_at, "알림톡 잔액 부족",
                    f"잔액 {context['balance']}원\n알림 기준 {context['threshold']}원", False)
        reason = MESSAGING_STATES.get(context.get("state"))
        if reason:
            body = f"점검 대상 {context.get('count', 1)}건"
            if context.get("rejected_at"):
                body = f"발송 시각 {context['rejected_at']} (한국 시간)\n해당 분 누적 {context['count']}건"
            return event.created_at, reason, body, False
    if event.kind == "user_incidents" and context:
        source = "화면 오류" if context["source"] == "frontend" else "서버 오류"
        return event.created_at, source, f"같은 오류가 15분 구간에 {context['count']}회 기록됐습니다.", False
    return None


def _sources(events):
    """One lookup per source type. Match the original tenant again before use."""
    ids = {}
    for event in events:
        kind, key, tenant = _reference(event)
        if re.fullmatch(r"[1-9][0-9]{0,17}", key):
            ids.setdefault(kind, []).append(int(key))

    def keys(kinds):
        return [pk for kind in kinds for pk in ids.get(kind, ())]

    owner = getattr(settings, "OWNER_TENANT_ID", None)
    if owner:
        for lead in LandingConsultRequest.objects.filter(
            pk__in=keys(CONTACT), tenant_id=owner, source__in=CONTACT.values(), privacy_agreed=True,
        ).only("source", "name", "phone", "interest", "message", "created_at"):
            kind = "demo" if lead.source == "promo-demo" else "contact"
            yield (kind, str(lead.pk), owner), (lead.created_at, lead.interest, lead, False)

    for post in PostEntity.objects.filter(
        platform_support_q(), pk__in=keys(TICKETS | {"support"}), post_type="board",
    ).only("created_at", "tenant_id", "support_kind", "title", "content", "author_role", "post_type"):
        kind = support_kind_for_post(post)
        if post.support_kind == "feedback" and post.title.startswith(LANDING_DESIGN_TITLE_PREFIX):
            kind = "design"
        yield (kind, str(post.pk), post.tenant_id), (post.created_at, support_subject(post.title), post.content, True)
        if post.pk in ids.get("support", ()):
            yield ("support", str(post.pk), post.tenant_id), (
                post.created_at, support_subject(post.title), post.content, True,
            )

    for reply in PostReply.objects.filter(
        pk__in=ids.get("followup", ()), author_role="staff", post__post_type="board",
    ).select_related("post"):
        if reply.tenant_id == reply.post.tenant_id and support_kind_for_post(reply.post):
            yield ("followup", str(reply.pk), reply.tenant_id), (
                reply.created_at, support_subject(reply.post.title), reply.content, True,
            )

    for log in OpsAuditLog.objects.filter(
        pk__in=ids.get("incident", ()), action="user_incident.manual",
    ).only("target_tenant_id", "payload", "created_at"):
        if isinstance(log.payload, dict):
            yield ("incident", str(log.pk), log.target_tenant_id), (
                log.created_at, "문제 신고", log.payload.get("description"), False,
            )


def mail_details(events, *, limit_batch=False):
    sources = dict(_sources(events))
    details = []
    size = 2
    for index, event in enumerate(events):
        source = sources.get(_reference(event)) or _alert(event)
        if not source:
            continue
        at, title, body, html = source
        title = " ".join(plain(title).split())
        if isinstance(body, LandingConsultRequest):
            body = consult_body(body)
        else:
            body = plain(body, html=html) or "(작성한 본문 없음)"
        entry = [event.kind, timezone.localtime(at).strftime("%Y-%m-%d %H:%M"), title, body]
        if len(json.dumps(entry, ensure_ascii=False).encode()) > CONTENT_BYTES - 64:
            entry[3] = body[:2600] + "\n… 긴 글의 나머지는 문의 운영함에서 확인해 주세요."
        length = len(json.dumps(entry, ensure_ascii=False).encode()) + 2
        if size + length > CONTENT_BYTES:
            # A later claim will take the rest, including the first non-fitting message.
            if limit_batch and index:
                del events[index:]
            break
        size += length
        details.append(entry)
    return details


def seal_details(public_key, claim, details):
    """Envelope for this invocation only. The cron runner keeps the private key in memory."""
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = serialization.load_der_public_key(base64.b64decode(public_key, validate=True))
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 2048:
        raise ValueError("Invalid mail transport key")
    secret = Fernet.generate_key()
    wrapped = key.encrypt(secret, padding.OAEP(padding.MGF1(hashes.SHA256()), hashes.SHA256(), None))
    content = json.dumps([claim, details], ensure_ascii=False).encode()
    return [base64.b64encode(wrapped).decode(), Fernet(secret).encrypt(content).decode()]
