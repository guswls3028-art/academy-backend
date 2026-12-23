"""Main-only cron bridge. The runner can publish, the API image alone can read the DB."""
import json
import os
import re
import subprocess
import time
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
    "circuit_open": "외부 API 연결 중단",
}


def render(counts):
    """Only known labels, bounded integers and fixed console links cross into mail."""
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
    lines.extend(["", "운영자 계정으로 로그인하면 상세 내용을 볼 수 있습니다."])
    if "design" in counts:
        lines.append("홈페이지 디자인 요청  " + ROOT + "inbox?view=landing-design")
    if counts.keys() & (REQUEST_LABELS.keys() - {"design", "billing"}) or "unanswered_inbox" in counts:
        lines.append("문의 운영함  " + ROOT + "inbox")
    if "billing" in counts:
        lines.append("입금 확인  " + ROOT + "billing")
    if counts.keys() & ALERT_LABELS.keys():
        lines.append("운영 점검 기록  " + ROOT + "automation")
    return subject, "\n".join(lines)


def aws(*args):
    # Never echo untrusted command output, runtime settings or customer text in CI.
    result = subprocess.run(
        ["aws", *args, "--region", REGION, "--output", "json"],
        capture_output=True, text=True, timeout=35, check=False,
        env={**os.environ, "AWS_MAX_ATTEMPTS": "1" if args[:2] == ("sns", "publish") else "3"},
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed")
    return json.loads(result.stdout)


def run_command(instance, image, operation):
    # The successful manifest can still reference a pre-outbox image during rollout.
    command = (
        'set -eu; docker run --rm --env-file /opt/api.env --network container:academy-api '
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
            payloads = [line.removeprefix("ACADEMY_MAIL=")
                        for line in invocation["StandardOutputContent"].splitlines()
                        if line.startswith("ACADEMY_MAIL=")]
            if len(payloads) != 1:
                break
            if payloads[0] == "legacy" and operation == "--claim":
                print("Promoted image predates developer mail.")
                return {}
            return json.loads(payloads[0])
        if invocation["Status"] not in {"Pending", "InProgress", "Delayed"}:
            break
    raise RuntimeError("Developer mail management command failed")


def deliver(instance, image):
    match = re.fullmatch(r"(\d{12})\.dkr\.ecr\.ap-northeast-2\.amazonaws\.com/academy-api@sha256:[0-9a-f]{64}", image)
    if not match or not re.fullmatch(r"i-[0-9a-f]{8,17}", instance):
        raise ValueError("Invalid runtime target")
    batch = run_command(instance, image, "--claim")
    if batch == {}:
        print("No pending developer mail.")
        return
    if not isinstance(batch, dict) or set(batch) != {"claim", "counts"}:
        raise ValueError("Invalid claim response")
    claim = UUID(hex=batch["claim"]).hex
    subject, body = render(batch["counts"])
    receipt = aws("sns", "publish", "--topic-arn", f"arn:aws:sns:{REGION}:{match[1]}:academy-ops-alerts",
                  "--subject", subject, "--message", body)
    if not receipt.get("MessageId"):
        raise RuntimeError("Missing SNS publish receipt")
    count = sum(batch["counts"].values())
    # Once SNS accepts, only retry the idempotent receipt write, never the publish.
    for attempt in range(2):
        try:
            if run_command(instance, image, f"--ack {claim}") == {"ack": count}:
                print(f"Developer mail accepted and acknowledged for {count} events.")
                return
        except (RuntimeError, subprocess.TimeoutExpired, ValueError):
            if attempt:
                raise
    raise RuntimeError("Developer mail acknowledgement mismatch")


if __name__ == "__main__":
    deliver(os.environ["INSTANCE_ID"], os.environ["ECR_IMAGE"])
