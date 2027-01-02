"""Converge only the Academy developer clock, with a shared lock and a no-send probe."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import bundle
import clock_stack as stack
import clock_state as state

sys.path.insert(0, str(stack.ROOT / "scripts/v1"))
import deployment_lock as lock  # noqa: E402

REGION = state.REGION


def checked(*args):
    return subprocess.check_output(args, cwd=stack.ROOT, text=True, encoding="utf-8").strip()


def verified_release(db):
    checked("pwsh", "-NoProfile", "-File", "scripts/v1/assert-production-source-freshness.ps1")
    manifest = json.loads((stack.ROOT / "docs/reports/release-manifest.latest.json").read_text())
    item = state.release_item(manifest)
    replica = db.get_item(TableName=state.TABLE, Key={"videoId": item["videoId"]}, ConsistentRead=True)
    if replica.get("Item") != item:
        raise RuntimeError("Clock digest differs from promoted release")
    return item["sha"]["S"]


def current(cf, name):
    try:
        return cf.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ValidationError" and "does not exist" in str(exc):
            return None
        raise


def converge(cf, name, template):
    prior = current(cf, name)
    args = dict(StackName=name, TemplateBody=json.dumps(template), Capabilities=["CAPABILITY_IAM"])
    if prior:
        if not any(t["Key"] == "Owner" and t["Value"] == stack.NAME for t in prior["Tags"]):
            raise RuntimeError("Unmanaged stack")
        try:
            cf.update_stack(**args)
        except ClientError as exc:
            if "No updates are to be performed" not in str(exc):
                raise
            return prior
    else:
        cf.create_stack(**args, Tags=[{"Key": "Owner", "Value": stack.NAME}])
    wait = "stack_update_complete" if prior else "stack_create_complete"
    cf.get_waiter(wait).wait(StackName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 105})
    return current(cf, name)


def upload(session, cf, account, data):
    storage = converge(cf, stack.NAME + "-artifacts", {
        "Resources": {"Code": stack.resource("S3::Bucket",
            PublicAccessBlockConfiguration=dict(BlockPublicAcls=True, IgnorePublicAcls=True,
                                                BlockPublicPolicy=True, RestrictPublicBuckets=True),
            BucketEncryption={"ServerSideEncryptionConfiguration": [
                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})},
        "Outputs": {"Bucket": {"Value": {"Ref": "Code"}}},
    })
    bucket = storage["Outputs"][0]["OutputValue"]
    digest = hashlib.sha256(data)
    key = digest.hexdigest() + ".zip"
    s3 = session.client("s3")
    args = dict(Bucket=bucket, Key=key, ExpectedBucketOwner=account)
    checksum = base64.b64encode(digest.digest()).decode()
    try:
        s3.put_object(**args, Body=data, IfNoneMatch="*", ChecksumSHA256=checksum)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "PreconditionFailed":
            raise
    if s3.head_object(**args, ChecksumMode="ENABLED").get("ChecksumSHA256") != checksum:
        raise RuntimeError("Clock package mismatch")
    return bucket, key


def verify_clock(session, enabled, data):
    fn = session.client("lambda", config=Config(read_timeout=435, retries={"total_max_attempts": 1}))
    cfg = fn.get_function_configuration(FunctionName=stack.NAME)
    if cfg["CodeSha256"] != base64.b64encode(hashlib.sha256(data).digest()).decode():
        raise RuntimeError("Unexpected function code")
    statements = json.loads(fn.get_policy(FunctionName=stack.NAME)["Policy"])["Statement"]
    eb = session.client("events")
    for kind, cron in stack.SCHEDULES.items():
        rule = stack.NAME + "-" + kind
        info = eb.describe_rule(Name=rule)
        targets = eb.list_targets_by_rule(Rule=rule)["Targets"]
        if (info["ScheduleExpression"] != cron or info["State"] != ("ENABLED" if enabled else "DISABLED")
                or [t["Arn"] for t in targets] != [cfg["FunctionArn"]]):
            raise RuntimeError("Unexpected event target")
        if not any(s.get("Effect") == "Allow" and s.get("Resource") == cfg["FunctionArn"]
                   and s.get("Action") == "lambda:InvokeFunction"
                   and s.get("Principal") == {"Service": "events.amazonaws.com"}
                   and s.get("Condition") == {"ArnLike": {"AWS:SourceArn": info["Arn"]}} for s in statements):
            raise RuntimeError("Expected invocation permission missing for " + rule)
    return fn


def read_template(cf):
    existing = cf.get_template(StackName=stack.NAME)["TemplateBody"]
    return json.loads(existing) if isinstance(existing, str) else existing


def stop_before_update(session, cf, db):
    if not current(cf, stack.NAME):
        return
    template = read_template(cf)
    for resource in template["Resources"].values():
        if resource["Type"] == "AWS::Events::Rule":
            resource["Properties"]["State"] = "DISABLED"
        if resource["Type"] == "AWS::CloudWatch::Alarm":
            resource["Properties"]["ActionsEnabled"] = False
    converge(cf, stack.NAME, template)
    eb = session.client("events")
    for kind in stack.SCHEDULES:
        if eb.describe_rule(Name=stack.NAME+"-"+kind)["State"] != "DISABLED":
            raise RuntimeError("Clock still enabled")
    # Allow any accepted event to expire before changing code. A crashed
    # invocation's lease may remain for ten minutes. Never steal it.
    time.sleep(120)
    item = db.get_item(TableName=state.TABLE, Key={"videoId": {"S": state.LEASE}},
                       ConsistentRead=True).get("Item", {})
    if int(item.get("leaseUntil", {}).get("N", 0)) >= time.time():
        raise RuntimeError("Clock still busy; left paused")


def apply(session, owner, mode, account, data, pin, mail):
    cf, db = session.client("cloudformation"), session.client("dynamodb")
    release = verified_release(db)
    lock.assert_owned(state.TABLE, owner)
    bucket, key = upload(session, cf, account, data)
    if mode == "paused":
        stop_before_update(session, cf, db)
    if mode != "paused":
        # Mode changes may never implicitly install new code.
        fn = verify_clock(session, mode == "monitored", data)
        expected = stack.template(account, bucket, key, pin, mail, "live" if mode == "monitored" else "paused")
        existing = read_template(cf)
        if existing != expected:
            raise RuntimeError("Review changed stack or repository variables in paused mode first")
        if mode == "live":
            probe = fn.invoke(FunctionName=stack.NAME, Payload=b'{"probe":true}')
            if probe.get("FunctionError") or json.load(probe["Payload"]) != {
                    "ok": True, "mode": "probe", "release": release}:
                raise RuntimeError("No-send probe failed; check sanitized clock logs")
            print("SEALED_PROBE_OK", release, flush=True)
        else:
            alarms = session.client("cloudwatch").describe_alarms(
                AlarmNames=[stack.NAME + "-" + k + "-missing" for k in stack.SCHEDULES])["MetricAlarms"]
            if len(alarms) != 2 or any(a["StateValue"] != "OK" for a in alarms):
                raise RuntimeError("Both real schedules must have healthy heartbeats")
    if verified_release(db) != release:
        raise RuntimeError("Release changed during verification")
    lock.assert_owned(state.TABLE, owner)
    converge(cf, stack.NAME, stack.template(account, bucket, key, pin, mail, mode))
    verify_clock(session, mode != "paused", data)
    print("CLOCK_APPLIED", mode, release, key[:12], flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["paused", "live", "monitored"])
    parser.add_argument("--sha256", required=True, help="SHA-256 of the tested Linux package")
    args = parser.parse_args()
    session = boto3.Session(region_name=REGION)
    os.environ["AWS_REGION"] = REGION
    account = session.client("sts").get_caller_identity()["Account"]
    cli_account = checked("aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    if account != "809466760795" or cli_account != account:
        raise RuntimeError("Unexpected production account")
    pin = checked("gh", "variable", "get", "ACADEMY_MAIL_SUBSCRIPTION_SHA256")
    mail = checked("gh", "variable", "get", "ACADEMY_DEVELOPER_MAIL")
    if not re.fullmatch("[a-f0-9]{64}", pin) or mail not in ("enabled", "disabled"):
        raise RuntimeError("Verify the subscription pin and mail switch")
    data = bundle.bundle()
    if hashlib.sha256(data).hexdigest() != args.sha256:
        raise RuntimeError("Unverified clock package")
    verified_release(session.client("dynamodb"))
    owner = "dev-alerts-" + uuid.uuid4().hex
    lock.acquire(state.TABLE, owner, 1800)
    try:
        apply(session, owner, args.mode, account, data, pin, mail)
    finally:
        lock.release(state.TABLE, owner)
        print("CLOCK_LOCK_RELEASED", flush=True)


if __name__ == "__main__":
    main()
