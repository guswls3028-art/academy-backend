"""Exercise the production clock with local AWS responses and a deterministic UTC slot."""
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from scripts.v1.dev_alert_clock import clock_state as state, runner

ACCOUNT = "000000000000"
TOPIC = f"arn:aws:sns:{state.REGION}:{ACCOUNT}:academy-ops-alerts"
INSTANCE = "i-12345678"
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE = f"{ACCOUNT}.dkr.ecr.{state.REGION}.amazonaws.com/academy-api@{DIGEST}"
SLOT = int(datetime(2027, 1, 2, 3, tzinfo=timezone.utc).timestamp())
CONTEXT = SimpleNamespace(aws_request_id="owner",
                          invoked_function_arn=f"arn:aws:lambda:{state.REGION}:{ACCOUNT}:function:{runner.NAME}")
MANIFEST = {"schemaVersion": 1, "status": "successful", "complete": True, "gitSha": SHA,
            "images": {"academy-api": {"digest": DIGEST}}}


def event(minute=0):
    mode = "full" if minute == 2 else "fast"
    return {"account": ACCOUNT, "region": state.REGION, "source": "aws.events", "detail-type": "Scheduled Event",
            "time": f"2027-01-02T03:{minute:02}:17Z",
            "resources": [f"arn:aws:events:{state.REGION}:{ACCOUNT}:rule/{runner.NAME}-{mode}"]}


def error(code):
    return ClientError({"Error": {"Code": code, "Message": "private request content"}}, "Test")


def result(output="", status="Success"):
    return {"Status": status, "StandardOutputContent": output, "StandardErrorContent": "private stderr"}


def instance(name=INSTANCE, lifecycle="InService", health="Healthy"):
    return {"InstanceId": name, "LifecycleState": lifecycle, "HealthStatus": health}


@pytest.fixture
def aws(monkeypatch):
    # Patch the module's clock only. Never create SDK clients or consult ambient credentials.
    fake = SimpleNamespace(**{key: Mock() for key in ("dynamodb", "autoscaling", "ssm", "sns", "ecr")})
    fake.ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": DIGEST}]}
    monkeypatch.setattr(runner.boto3, "client", lambda service, **kwargs: getattr(fake, service))
    clock = SimpleNamespace(time=Mock(return_value=SLOT), monotonic=Mock(side_effect=range(1000)), sleep=Mock())
    monkeypatch.setattr(runner, "time", clock)
    monkeypatch.setattr(runner.mail, "aws", Mock(side_effect=AssertionError("Unexpected CLI call")))
    monkeypatch.setenv("AWS_REGION", state.REGION)
    monkeypatch.setenv("CLOCK_DOCUMENT", "test-clock-document")
    monkeypatch.setenv("ACADEMY_DEVELOPER_MAIL", "enabled")
    pin = TOPIC + ":approved"
    monkeypatch.setenv("ACADEMY_MAIL_SUBSCRIPTION_SHA256", hashlib.sha256(pin.encode()).hexdigest())
    fake.sns.list_subscriptions_by_topic.return_value = {
        "Subscriptions": [{"TopicArn": TOPIC, "Protocol": "email", "SubscriptionArn": pin}]}
    fake.sns.publish.return_value = {"MessageId": "accepted"}
    fake.dynamodb.get_item.return_value = {"Item": state.release_item(MANIFEST)}
    fake.autoscaling.describe_auto_scaling_groups.return_value = {"AutoScalingGroups": [{
        "AutoScalingGroupName": runner.ASG,
        "Instances": [instance("i-ffffffff"), instance("i-00000000", "Pending"),
                      instance("i-00000001", health="Unhealthy"), instance()]}]}
    fake.ssm.send_command.return_value = {"Command": {"CommandId": "cmd"}}
    return fake


def operations(aws):
    return [c.kwargs["Parameters"]["Operation"][0] for c in aws.ssm.send_command.call_args_list]


@pytest.mark.parametrize("changes", [
    {"account": "111111111111"}, {"region": "us-east-1"}, {"source": "other"}, {"detail-type": "Other"},
    {"resources": []}, {"resources": event(2)["resources"]}, {"time": event(1)["time"]},
])
def test_rejects_untrusted_event_before_lease(aws, changes):
    with pytest.raises(ValueError):
        runner.execute({**event(), **changes}, CONTEXT)
    aws.dynamodb.update_item.assert_not_called()


def test_slot_and_probe_boundaries():
    assert runner.parse_event(event(5), ACCOUNT, SLOT + 414) == ("fast", SLOT + 300)
    for offset in (-6, 115):
        with pytest.raises(ValueError):
            runner.parse_event(event(), ACCOUNT, SLOT + offset)
    for invalid in ({"probe": 1}, {"probe": True, "extra": "ignored"}):
        with pytest.raises((KeyError, ValueError)):
            runner.parse_event(invalid, ACCOUNT, SLOT)


def test_manifest_rejects_incomplete_or_mutable_images():
    for invalid in ({"complete": False}, {"status": "candidate"}, {"schemaVersion": 0}, {"gitSha": "main"},
                    {"images": {"academy-api": {"digest": "latest"}}}):
        with pytest.raises(ValueError):
            state.release_item({**MANIFEST, **invalid})


def test_lease_guards_high_water_mark_and_owner_across_manual_runs():
    lease = state.lease_request("first", SLOT, SLOT)
    assert "leaseUntil < :now" in lease["ConditionExpression"]
    assert "lastSlot < :slot" in lease["ConditionExpression"]
    assert "lastSlot=:slot" in lease["UpdateExpression"]
    assert lease["ExpressionAttributeValues"][":slot"] == {"N": str(SLOT)}
    manual = state.lease_request("manual", SLOT)
    assert manual["Key"] == lease["Key"] != {"videoId": {"S": state.RELEASE}}
    assert "lastSlot" not in str(manual)
    release = state.release_request("first")
    assert release["ConditionExpression"] == "leaseOwner=:owner"
    assert release["ExpressionAttributeValues"] == {":owner": {"S": "first"}}
    assert release["UpdateExpression"] == "REMOVE leaseUntil, leaseOwner"


@pytest.mark.parametrize(("minute", "mode", "metric"), [(0, "fast", "FastSuccess"), (2, "full", "FullSuccess")])
def test_one_verified_host_and_heartbeat_per_slot(aws, minute, mode, metric, monkeypatch, capsys):
    slot = SLOT + 60 * minute
    runner.time.time.return_value = slot + 20
    monkeypatch.setenv("ACADEMY_DEVELOPER_MAIL", "disabled")
    db = aws.dynamodb
    db.update_item.side_effect = [{}, {}, error("ConditionalCheckFailedException")]
    db.get_item.side_effect = [{"Item": state.release_item(MANIFEST)}, {"Item": {"lastSlot": {"N": str(slot)}}}]
    aws.ssm.get_command_invocation.side_effect = [
        error("InvocationDoesNotExist"), result(status="InProgress"), result()]
    assert runner.handler(event(minute), CONTEXT) == {"ok": True, "mode": mode, "release": SHA}
    assert runner.handler(event(minute), CONTEXT) == {"duplicate": True}
    assert [c.kwargs for c in db.update_item.call_args_list] == [
        state.lease_request("owner", slot + 20, slot), state.release_request("owner"),
        state.lease_request("owner", slot + 20, slot)]
    assert all(c.kwargs["ConsistentRead"] for c in db.get_item.call_args_list)
    aws.autoscaling.describe_auto_scaling_groups.assert_called_once_with(AutoScalingGroupNames=[runner.ASG])
    aws.ssm.send_command.assert_called_once_with(DocumentName="test-clock-document", InstanceIds=[INSTANCE],
        TimeoutSeconds=45, Parameters={"ImageDigest": [DIGEST], "Operation": [mode], "PublicKey": ["none"]})
    aws.sns.publish.assert_not_called()
    metrics = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert len(metrics) == 1 and metrics[0][metric] == 1


def test_contention_waits_for_other_owner_and_expires_safely(aws):
    db = aws.dynamodb
    db.get_item.return_value = {"Item": {"lastSlot": {"N": str(SLOT - 300)}}}
    conflict = error("ConditionalCheckFailedException")
    db.update_item.side_effect = [conflict, {}, conflict]
    assert runner.acquire(db, "next", SLOT)
    runner.time.sleep.assert_called_once()
    runner.time.time.return_value = SLOT + 110
    with pytest.raises(RuntimeError, match="already running"):
        runner.acquire(db, "next", SLOT)
    assert all("REMOVE" not in c.kwargs["UpdateExpression"] for c in db.update_item.call_args_list)


@pytest.mark.parametrize("failure", ["digest", "sha", "stale", "wrong_group", "no_healthy_instance"])
def test_bad_release_or_group_releases_lease_without_dispatch(aws, failure):
    group = aws.autoscaling.describe_auto_scaling_groups.return_value["AutoScalingGroups"][0]
    if failure in ("digest", "sha"):
        aws.dynamodb.get_item.return_value["Item"][failure]["S"] = "latest"
    elif failure == "stale":
        aws.ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": "sha256:" + "f"*64}]}
    elif failure == "wrong_group":
        group["AutoScalingGroupName"] = "preprod"
    else:
        group["Instances"] = [instance(health="Unhealthy")]
    with pytest.raises(RuntimeError, match="Developer checks incomplete"):
        runner.handler(event(), CONTEXT)
    aws.dynamodb.update_item.assert_called_with(**state.release_request("owner"))
    aws.ssm.send_command.assert_not_called()


def test_probe_only_checks_dry_rules_and_synthetic_mail(aws, monkeypatch, capsys):
    monkeypatch.setattr(runner.mail, "open_details", Mock(return_value=[
        ["contact", "2000-01-01 00:00", "문의", "강의 개설 방법"]]))
    aws.ssm.get_command_invocation.side_effect = [result(), result('ACADEMY_MAIL={"sealed":["wrapped","body"]}')]
    assert runner.handler({"probe": True}, CONTEXT)["mode"] == "probe"
    assert operations(aws) == ["dry", "--probe"]
    aws.sns.list_subscriptions_by_topic.assert_called_once_with(TopicArn=TOPIC)
    aws.sns.publish.assert_not_called()
    assert "_aws" not in capsys.readouterr().out


CLAIM = "c" * 32
RESERVED = "ACADEMY_MAIL=" + json.dumps({"claim": CLAIM, "counts": {"bug": 1}})


def test_failed_checks_still_deliver_once_retry_only_ack_and_filter_output(aws, capsys):
    report = ("[expiring_3d] rows=1\n[audit_failed_24h] rows=2\nhomework_progress recovered=1 errors=0\n"
              "private content\n[private] rows=7\nhomework_progress phone=01012345678\n[user_incidents] rows=1 private")
    aws.ssm.get_command_invocation.side_effect = [
        result(report, "Failed"), result(RESERVED), error("AccessDenied"), result('ACADEMY_MAIL={"ack":1}')]
    with pytest.raises(RuntimeError, match="Developer checks incomplete"):
        runner.handler(event(), CONTEXT)
    assert operations(aws) == ["fast", "--claim", "--ack " + CLAIM, "--ack " + CLAIM]
    assert runner.CONFIG.retries["total_max_attempts"] == 1
    aws.sns.publish.assert_called_once()
    aws.dynamodb.update_item.assert_called_with(**state.release_request("owner"))
    log = capsys.readouterr().out
    for expected in ("[expiring_3d] rows=1", "[audit_failed_24h] rows=2", "homework_progress recovered=1 errors=0",
                     "failed_stages checks"):
        assert expected in log
    for hidden in ("private", "01012345678", CLAIM, "ACADEMY_MAIL=", "FastSuccess"):
        assert hidden not in log


def test_unknown_publish_outcome_is_never_retried_or_acknowledged(aws, capsys):
    aws.ssm.get_command_invocation.side_effect = [result(), result(RESERVED)]
    aws.sns.publish.side_effect = error("RequestTimeout")
    with pytest.raises(RuntimeError, match="Developer checks incomplete") as exc:
        runner.handler(event(), CONTEXT)
    assert exc.value.__context__ is None
    assert operations(aws) == ["fast", "--claim"]
    aws.sns.publish.assert_called_once()
    log = capsys.readouterr().out
    assert "failed_stages mail" in log and "private" not in log and "FastSuccess" not in log


def test_mail_rejects_target_switch_and_poll_timeout_without_resending(aws):
    transport = runner.Transport(INSTANCE, IMAGE)
    with pytest.raises(ValueError, match="Target mismatch"):
        transport.command(INSTANCE, IMAGE.replace(DIGEST, "latest"), "--claim")
    aws.ssm.send_command.assert_not_called()
    runner.time.monotonic.side_effect = [0, 1, 150]
    aws.ssm.get_command_invocation.return_value = result(status="Pending")
    with pytest.raises(RuntimeError, match="SSM command did not finish"):
        transport.execute("full")
    assert operations(aws) == ["full"]
