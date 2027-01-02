"""The cron runner can publish, the verified API image alone can read the DB."""
import base64
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
from collections import Counter
from uuid import UUID

REGION = "ap-northeast-2"
ROOT = "https://dev.hakwonplus.com/dev/"
REQUEST_LABELS = {
    "design": "홈페이지 디자인 요청",
    "feedback": "건의·문의",
    "bug": "버그 제보",
    "followup": "문의 후속 댓글",
    "contact": "도입 문의",
    "demo": "데모 신청",
    "incident": "문제 신고",
    "billing": "입금 확인 요청",
}
ALERT_LABELS = {
    "user_incidents": "사용자 오류 그룹",
    "work_record_date_anomalies": "근무 기록 날짜 검토",
    "messaging_delivery_health": "알림톡 잔액·재시도 검토",
    "expiring_3d": "서비스 만료 임박",
    "overdue_invoices": "연체·실패 인보이스",
    "stale_processing_payments": "결제 처리 지연",
    "card_reconciliation_required": "카드 결제 대사",
    "partial_refund_reconciliation_required": "부분 환불 대사",
    "audit_failed_24h": "실패 작업 증가",
    "unanswered_inbox": "24시간 이상 미답변 문의",
    "stale_workers": "워커 응답 중단",
    "caption_failures": "영상 자막 반복 실패",
    "wrong_note_batch_failures": "오답노트 출력 반복 실패",
    "teacher_draft_failures": "교사용 AI 초안 반복 실패",
    "excel_parsing_failures": "엑셀 명부 처리 오류 반복",
    "circuit_open": "외부 API 연결 중단",
}


def render(counts, details=()):
    """Keep mail headers and links fixed. Quote customer input only in the plain-text body."""
    labels = {**REQUEST_LABELS, **ALERT_LABELS}
    if not isinstance(counts, dict) or not counts or any(
        kind not in labels or type(n) is not int or n < 1 for kind, n in counts.items()
    ) or sum(counts.values()) > 500:
        raise ValueError("Invalid notification counts")
    first = next(label for kind, label in labels.items() if kind in counts)
    subject = f"[학원플러스] {first}"
    if len(counts) > 1:
        subject += f" 외 {len(counts) - 1}종"
    lines = ["새 요청과 운영 알림을 확인해 주세요.", ""]
    for kind, label in labels.items():
        if kind in counts:
            lines.append(f"• {label} {counts[kind]}건")
    remaining = Counter(counts)
    for kind, at, title, body in details:
        if (
            remaining[kind] <= 0
            or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", at)
            or not isinstance(title, str) or not isinstance(body, str)
            or "\n" in title
            or any(c != "\n" and unicodedata.category(c).startswith("C") for c in title + body)
        ):
            raise ValueError("Invalid operator mail detail")
        remaining[kind] -= 1
        lines.extend(["", f"{labels[kind]} · {at} (한국 시간)"])
        if title:
            lines.append(f"제목  {title}")
        lines.extend("│ " + line for line in body.splitlines())
    lines.append("")
    if details:
        if any(remaining.values()):
            lines.append(f"상세 내용이 생략된 {sum(remaining.values())}건은 운영 화면에서 확인해 주세요.")
        lines.append("첨부 확인과 답변·처리에는 운영자 로그인이 필요합니다.")
    else:
        lines.append("운영자 계정으로 로그인하면 상세 내용을 볼 수 있습니다.")
    if "design" in counts:
        lines.append("홈페이지 디자인 요청  " + ROOT + "inbox?view=landing-design")
    if counts.keys() & (REQUEST_LABELS.keys() - {"design", "billing"}) or "unanswered_inbox" in counts:
        lines.append("문의 운영함  " + ROOT + "inbox")
    if "billing" in counts:
        lines.append("입금 확인  " + ROOT + "billing")
    if counts.keys() & ALERT_LABELS.keys():
        lines.append("운영 점검 기록  " + ROOT + "automation")
    return subject, "\n".join(lines)


def aws(*args, stdin=None):
    # Never echo untrusted command output, runtime settings or customer text in CI.
    result = subprocess.run(
        ["aws", *args, "--region", REGION, "--output", "json"],
        capture_output=True, text=True, timeout=35, check=False, input=stdin,
        env={**os.environ, "AWS_MAX_ATTEMPTS": "1" if args[:2] == ("sns", "publish") else "3"},
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed")
    return json.loads(result.stdout)


def parse_mail_output(stdout, operation):
    """Accept one management command result without echoing SSM output."""
    marker = "ACADEMY_MAIL="
    if isinstance(stdout, str) and stdout.count(marker) == 1:
        for line in stdout.splitlines():
            if not line.startswith(marker):
                continue
            payload = line.removeprefix(marker)
            if payload == "legacy" and operation == "--claim":
                print("Promoted image predates developer mail.")
                return {}
            try:
                result = json.loads(payload)
            except ValueError:
                break
            if isinstance(result, dict):
                return result
    raise RuntimeError("Invalid developer mail command output")


def run_command(instance, image, operation, *, public_key=None):
    if public_key and not re.fullmatch(r"[A-Za-z0-9+/]{380,420}={0,2}", public_key):
        raise ValueError("Invalid transport key")
    # The successful manifest can still reference a pre-outbox image during rollout.
    command = (
        'set -eu; docker run --rm --env-file /opt/api.env --network container:academy-api '
        + (f"-e ACADEMY_MAIL_PUBLIC_KEY={public_key} " if public_key else "")
        + image + " sh -ec '"
        'if test -f apps/core/management/commands/developer_mail.py; then '
        f'python manage.py developer_mail {operation}; '
        'else echo ACADEMY_MAIL=legacy; fi\''
    )
    result = aws("ssm", "send-command", "--instance-ids", instance,
                 "--document-name", "AWS-RunShellScript", "--timeout-seconds", "90",
                 "--parameters", json.dumps({"commands": [command]}))
    command_id = result["Command"]["CommandId"]
    for _ in range(30):
        time.sleep(3)
        try:
            invocation = aws("ssm", "get-command-invocation", "--command-id", command_id,
                             "--instance-id", instance)
        except RuntimeError:
            continue  # Invocation may not be visible immediately.
        if invocation["Status"] == "Success":
            return parse_mail_output(invocation.get("StandardOutputContent"), operation)
        if invocation["Status"] not in {"Pending", "InProgress", "Delayed"}:
            break
    raise RuntimeError("Developer mail management command failed")


def transport_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private, base64.b64encode(public).decode()


def open_details(private, claim, sealed):
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        wrapped, ciphertext = sealed
        secret = private.decrypt(
            base64.b64decode(wrapped, validate=True),
            padding.OAEP(padding.MGF1(hashes.SHA256()), hashes.SHA256(), None),
        )
        receipt, details = json.loads(Fernet(secret).decrypt(ciphertext.encode()))
        if receipt == claim and isinstance(details, list) and details:
            return details
    except Exception:
        pass
    raise ValueError("Invalid sealed mail content")


def require_operator(topic, expected, *, transport=None):
    # No other endpoint, including pending subscriptions, is permitted.
    result = (transport.subscriptions(topic) if transport is not None else
              aws("sns", "list-subscriptions-by-topic", "--topic-arn", topic))
    subscriptions = result.get("Subscriptions", [])
    if len(subscriptions) == 1 and not result.get("NextToken"):
        sub = subscriptions[0]
        arn = sub.get("SubscriptionArn", "")
        if (sub.get("Protocol") == "email" and sub.get("TopicArn") == topic
                and arn.startswith(topic + ":")
                and hashlib.sha256(arn.encode()).hexdigest() == expected):
            return
    raise RuntimeError("Operator email subscription mismatch")


def deliver(instance, image, *, probe=False, transport=None):
    match = re.fullmatch(r"(\d{12})\.dkr\.ecr\.ap-northeast-2\.amazonaws\.com/academy-api@sha256:[0-9a-f]{64}", image)
    if not match or not re.fullmatch(r"i-[0-9a-f]{8,17}", instance):
        raise ValueError("Invalid runtime target")
    topic = f"arn:aws:sns:{REGION}:{match[1]}:academy-ops-alerts"
    expected = os.environ.get("ACADEMY_MAIL_SUBSCRIPTION_SHA256")
    if transport is not None and not re.fullmatch(r"[0-9a-f]{64}", expected or ""):
        raise RuntimeError("Missing or invalid operator subscription pin")
    command = run_command if transport is None else transport.command
    private, public = transport_key() if expected else (None, None)
    if probe:
        if not expected:
            raise RuntimeError("Missing operator subscription pin")
        require_operator(topic, expected, transport=transport)
        sample = command(instance, image, "--probe", public_key=public)
        details = open_details(private, "probe", sample["sealed"])
        if "강의 개설 방법" not in render({"contact": 1}, details)[1]:
            raise RuntimeError("Developer mail probe failed")
        print("Verified operator subscription and sealed inquiry rendering. No publish or reservation.")
        return
    batch = command(instance, image, "--claim", public_key=public)
    if batch == {}:
        print("No pending developer mail.")
        return
    if not isinstance(batch, dict) or set(batch) not in ({"claim", "counts"}, {"claim", "counts", "sealed"}):
        raise ValueError("Invalid claim response")
    claim = UUID(hex=batch["claim"]).hex
    details = open_details(private, claim, batch["sealed"]) if "sealed" in batch else ()
    subject, body = render(batch["counts"], details)
    if details or transport is not None:
        require_operator(topic, expected, transport=transport)
    if transport is not None:
        receipt = transport.publish(topic, subject, body)
    else:
        receipt = aws("sns", "publish", "--topic-arn", topic,
                      "--subject", subject, "--message", "file:///dev/stdin", stdin=body)
    if not receipt.get("MessageId"):
        raise RuntimeError("Missing SNS publish receipt")
    count = sum(batch["counts"].values())
    # Once SNS accepts, only retry the idempotent receipt write, never the publish.
    for attempt in range(2):
        try:
            ack = command(instance, image, f"--ack {claim}")
            if ack == {"ack": count} and type(ack["ack"]) is int:
                print(f"Developer mail accepted and acknowledged for {count} events.")
                return
        except (RuntimeError, subprocess.TimeoutExpired, ValueError):
            if attempt:
                raise
    raise RuntimeError("Developer mail acknowledgement mismatch")


if __name__ == "__main__":
    deliver(os.environ["INSTANCE_ID"], os.environ["ECR_IMAGE"], probe=os.environ.get("MAIL_PROBE") == "true")
