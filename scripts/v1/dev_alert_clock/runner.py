"""Single scheduled executor. Never log SDK payloads, mail, credentials or SSM output."""
import json
import os
import re
import time
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if __package__:
    from . import clock_state as state
    from .. import send_developer_mail as mail
else:  # Lambda zip
    import clock_state as state
    import send_developer_mail as mail


NAME = "academy-v1-dev-alerts"
ASG = "academy-v1-api-asg"
CONFIG = Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1})


def parse_event(event, account, now):
    if set(event) == {"probe"} and event["probe"] is True:
        return "probe", None
    instant = datetime.strptime(event["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    mode = "full" if instant.minute == 2 else "fast"
    arn = f"arn:aws:events:{state.REGION}:{account}:rule/{NAME}-{mode}"
    if (event.get("account") != account or event.get("region") != state.REGION
            or event.get("source") != "aws.events" or event.get("detail-type") != "Scheduled Event"
            or event.get("resources") != [arn] or (mode == "fast" and instant.minute % 5)):
        raise ValueError("Unexpected event or time slot")
    slot = int(instant.replace(second=0).timestamp())
    if not -5 <= now - slot < 115:
        raise ValueError("Expired or premature scheduled event")
    return mode, slot


def select_instance(groups):
    if len(groups) != 1 or groups[0]["AutoScalingGroupName"] != ASG:
        raise RuntimeError("Unexpected API group")
    candidates = sorted(i["InstanceId"] for i in groups[0]["Instances"]
                        if i["LifecycleState"] == "InService" and i["HealthStatus"] == "Healthy")
    if not candidates or not re.fullmatch(r"i-[0-9a-f]{8,17}", candidates[0]):
        raise RuntimeError("No healthy API instance")
    return candidates[0]


class Transport:
    def __init__(self, instance, image):
        self.instance = instance
        self.image = image
        self.ssm = boto3.client("ssm", config=CONFIG)
        self.sns = boto3.client("sns", config=CONFIG)

    def subscriptions(self, topic):
        return self.sns.list_subscriptions_by_topic(TopicArn=topic)

    def publish(self, topic, subject, body):
        # Disable SDK retries. Only the database receipt can be retried safely.
        return self.sns.publish(TopicArn=topic, Subject=subject, Message=body)

    def execute(self, operation, *, public_key=None):
        response = self.ssm.send_command(
            DocumentName=os.environ["CLOCK_DOCUMENT"], InstanceIds=[self.instance],
            TimeoutSeconds=45, Parameters={
                "ImageDigest": [self.image.split("@")[1]], "Operation": [operation],
                "PublicKey": [public_key or "none"],
            },
        )
        deadline = time.monotonic() + (140 if operation in ("fast", "full", "dry") else 55)
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                info = self.ssm.get_command_invocation(
                    CommandId=response["Command"]["CommandId"], InstanceId=self.instance)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "InvocationDoesNotExist":
                    raise
                continue
            if info["Status"] not in ("Pending", "InProgress", "Delayed"):
                return info["Status"] == "Success", info.get("StandardOutputContent", "")
        raise RuntimeError("SSM command did not finish")

    def command(self, instance, image, operation, *, public_key=None):
        if (instance, image) != (self.instance, self.image):
            raise ValueError("Target mismatch")
        try:
            ok, output = self.execute(operation, public_key=public_key)
            if ok:
                return mail.parse_mail_output(output, operation)
        except Exception:
            pass
        raise RuntimeError("Mail command failed")


PROGRESS_KEYS = {
    "recovered", "overdue_or_repeated", "oldest_seconds", "max_failures", "errors",
    "before_overdue_or_repeated", "before_oldest_seconds", "before_max_failures", "elapsed_ms",
}


def safe_counter(line):
    rule = re.fullmatch(r"\[([a-z_0-9]+)\] rows=[0-9]+", line)
    if rule:
        return rule[1] in mail.ALERT_LABELS
    return (re.fullmatch(r"homework_progress(?: [a-z_]+=[0-9]+)+", line)
            and all(part.split("=")[0] in PROGRESS_KEYS for part in line.split()[1:]))


def run_tasks(transport, mode):
    probe = mode == "probe"
    failed = []
    try:
        ok, output = transport.execute("dry" if probe else mode)
        # Only the static command names and numeric counters can leave SSM.
        for line in output.splitlines():
            if safe_counter(line):
                print(line)
        if not ok:
            failed.append("checks")
    except Exception as exc:
        failed.append("checks:" + type(exc).__name__)
    if probe or os.environ.get("ACADEMY_DEVELOPER_MAIL") == "enabled":
        try:
            mail.deliver(transport.instance, transport.image, probe=probe, transport=transport)
        except Exception as exc:
            failed.append("mail:" + type(exc).__name__)
    if failed:
        raise RuntimeError(",".join(failed))


def acquire(db, owner, slot):
    deadline = time.monotonic() + 65
    while True:
        now = int(time.time())
        try:
            db.update_item(**state.lease_request(owner, now, slot))
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            item = db.get_item(TableName=state.TABLE, Key={"videoId": {"S": state.LEASE}},
                               ConsistentRead=True).get("Item", {})
            if slot is not None and int(item.get("lastSlot", {}).get("N", 0)) >= slot:
                return False
            if time.monotonic() >= deadline or (slot and now - slot >= 110):
                raise RuntimeError("Clock already running") from None
            time.sleep(3)


def execute(event, context):
    account = context.invoked_function_arn.split(":")[4]
    if os.environ["AWS_REGION"] != state.REGION or not re.fullmatch(r"\d{12}", account):
        raise RuntimeError("Unexpected account or region")
    mode, slot = parse_event(event, account, int(time.time()))
    db = boto3.client("dynamodb", config=CONFIG)
    owner = context.aws_request_id
    if not acquire(db, owner, slot):
        print("duplicate_slot", slot)
        return {"duplicate": True}
    try:
        release = db.get_item(TableName=state.TABLE, ConsistentRead=True,
                              Key={"videoId": {"S": state.RELEASE}})["Item"]
        digest, sha = release["digest"]["S"], release["sha"]["S"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RuntimeError("Invalid successful release")
        # An interrupted promotion can leave the replica behind. Never run an
        # alias or use it as a fallback for a missing verified manifest.
        images = boto3.client("ecr").describe_images(
            repositoryName="academy-api", imageIds=[{"imageTag": "latest"}])["imageDetails"]
        if [entry["imageDigest"] for entry in images] != [digest]:
            raise RuntimeError("Release replica drift")
        image = f"{account}.dkr.ecr.{state.REGION}.amazonaws.com/academy-api@{digest}"
        groups = boto3.client("autoscaling").describe_auto_scaling_groups(AutoScalingGroupNames=[ASG])
        transport = Transport(select_instance(groups["AutoScalingGroups"]), image)
        print(f"clock mode={mode} slot={slot} release={sha} digest={digest}")
        run_tasks(transport, mode)
    finally:
        db.update_item(**state.release_request(owner))
    if mode != "probe":
        # Independent CloudWatch heartbeat, including silence when the trigger itself fails.
        metric = "FullSuccess" if mode == "full" else "FastSuccess"
        print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": "Academy/DevAlerts", "Dimensions": [[]], "Metrics": [{"Name": metric}],
        }]}, metric: 1}))
    return {"ok": True, "mode": mode, "release": sha}


def handler(event, context):
    try:
        return execute(event, context)
    except Exception as exc:
        # Lambda otherwise records the complete SDK exception including request content.
        print("clock_failed", type(exc).__name__)
        pattern = r"(?:checks|mail)(?::\w+)?(?:,(?:checks|mail)(?::\w+)?)?"
        if type(exc) is RuntimeError and re.fullmatch(pattern, str(exc)):
            print("failed_stages", str(exc))
    raise RuntimeError("Developer checks incomplete")
