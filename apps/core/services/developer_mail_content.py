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
    "retryable_failed": "잔액 부족으로 알림톡 발송에 실패했습니다.",
    "ambiguous": "발송 결과가 불확실합니다. 중복 전송을 막기 위해 공급사 결과부터 확인해 주세요.",
    "worker_dependency_failure": "발송 프로그램의 필수 구성 요소를 불러오지 못했습니다.",
    "messaging_queue_ack_failed": "전송 작업의 완료 기록에 실패했습니다.",
    "class_attendance_admission_failed": "출석 알림 예약에 실패했습니다.",
}
HIDDEN = re.compile(
    # Consume the authentication scheme together with its value, including pasted headers.
    r"(?:(?:비밀\s*번호|비번|password|인증\s*(?:번호|코드)|OTP|토큰|(?:access[_ -]?|refresh[_ -]?)?token"
    r"|api[_ -]?key|authorization)(?:은|는|이|가)?"
    r"(?:\s*[:=]\s*|\s+(?=[^\s가-힣]))(?:(?:bearer|basic)\s+)?|(?:bearer|basic)\s+)"
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s,;()<>]+)"""
    r"|(?:[a-z]{1,16}://|www\.)[^\s<>]+"
    r"|(?<![a-z0-9._%+-])[a-z0-9._%+-]{1,128}@[a-z0-9.-]+\.[a-z]{2,63}"
    r"|(?<![\w.-])(?:[\w-]{1,63}\.)+[a-z]{2,63}(?![a-z0-9-])(?:[/?#]\S*)?"
    r"|(?:\+?82[\s().-]*)?(?:0?\d{1,3}[\s().-]*)?\d{3,4}[\s.-]*\d{4}",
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
    return HIDDEN.sub("[가림]", value).replace("<", "〈").replace(">", "〉").strip()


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
            return event.created_at, reason, f"점검 대상 {context.get('count', 1)}건", False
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
        ).only("source", "interest", "message", "created_at"):
            kind = "demo" if lead.source == "promo-demo" else "contact"
            yield (kind, str(lead.pk), owner), (lead.created_at, lead.interest, lead.message, False)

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
