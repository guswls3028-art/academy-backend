"""Create or update only stacks owned by this review deployment, with bounded waits."""

import json
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

import boto3
from botocore.exceptions import ClientError

from identity import ACCOUNT, REGION, TAGS, LOCK

REGISTRY = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
BASE = REGISTRY + "/academy-base@sha256:02c5f1ccce2a641182873a272ccadd308e27564beb75052eee50bb9eb7d58ac0"
API = REGISTRY + "/academy-api@sha256:e83bd8b2aa9649e6c61339e79895d9efc4ccb8eeb65957e242a107b451d99ed5"
TAGS_LIST = [{"Key": k, "Value": v} for k, v in TAGS.items()]


def session():
    if not __debug__:
        raise RuntimeError("Review deployment requires enabled verification assertions.")
    result = boto3.Session(region_name=REGION)
    if result.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise ValueError("Unexpected AWS account.")
    return result


@contextmanager
def locked(label):
    owner = "jsw-review-" + label + "-" + uuid.uuid4().hex[:10]

    def action(name):
        subprocess.run([sys.executable, str(LOCK), name, "--owner", owner, "--ttl-seconds", "1800"], check=True)

    action("acquire")
    try:
        yield lambda: action("assert-owned")
    finally:
        action("release")


def stack(aws, name, resources, *, wait_checks=120):
    if name not in {
        "academy-jsw-review-build", "academy-jsw-review-runtime", "academy-jsw-review-video",
        "academy-jsw-review-ai", "academy-jsw-review-tools", "academy-jsw-review-messaging",
        "academy-jsw-review-video-build", "academy-jsw-review-video-roles", "academy-jsw-review-video-access",
    }:
        raise ValueError("Unexpected stack.")
    cf = aws.client("cloudformation")
    template = json.dumps({"AWSTemplateFormatVersion": "2010-09-09", "Resources": resources}, separators=(",", ":"))
    args = dict(StackName=name, TemplateBody=template, Capabilities=["CAPABILITY_NAMED_IAM"], Tags=TAGS_LIST)
    try:
        old = cf.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as exc:
        if (
            exc.response["Error"]["Code"] != "ValidationError"
            or "does not exist" not in exc.response["Error"]["Message"]
        ):
            raise
        cf.create_stack(**args)
    else:
        if {t["Key"]: t["Value"] for t in old["Tags"]} != TAGS:
            raise ValueError("Stack ownership mismatch.")
        if old["StackStatus"] not in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"):
            raise ValueError("Stack is not ready: " + old["StackStatus"])
        try:
            cf.update_stack(**args)
        except ClientError as exc:
            if "No updates are to be performed" not in exc.response["Error"]["Message"]:
                raise
            return
    for _ in range(wait_checks):
        current = cf.describe_stacks(StackName=name)["Stacks"][0]["StackStatus"]
        if current in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
            return
        if "ROLLBACK" in current or "FAILED" in current:
            events = cf.describe_stack_events(StackName=name)["StackEvents"]
            for event in events:
                if str(event["ResourceStatus"]).endswith("FAILED"):
                    print(event["LogicalResourceId"], event.get("ResourceStatusReason", "")[:500])
                    break
            raise RuntimeError("Review stack failed: " + current)
        time.sleep(3)
    raise TimeoutError("Review stack did not become ready.")
