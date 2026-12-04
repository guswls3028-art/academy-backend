"""Plan the isolated ECS role policies and provision only the four dedicated review queues."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ACCOUNT = "809466760795"
REGION = "ap-northeast-2"
PREFIX = "academy-v1-development-jsw-review-"
ROLES = {"task": "academy-jsw-review-task", "execution": "academy-jsw-review-execution"}
VISIBILITY = {"ai": 1800, "tools": 1800, "messaging": 900, "video-delete-r2": 1800}
TAGS = {"Project": "academy", "Environment": "development", "Tenant": "jeongseongwon-lab", "ManagedBy": "academy-jsw-review"}
PARAMETERS = [f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/academy/jsw-review/{name}"
              for name in ("db", "db-client", "r2", "origin", "tunnel", "app")]
QUEUES = [f"arn:aws:sqs:{REGION}:{ACCOUNT}:{PREFIX}{name}" for name in VISIBILITY]
ECR = f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/academy-api"
IMAGE_REPOS = [ECR, *(ECR.replace("repository/academy-api", "repository/academy-jsw-review-"+name)
                     for name in ("pgbouncer", "cloudflared"))]
LOG_STREAM = f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/academy/jsw-review:log-stream:*"
VERSION = "2012-10-17"
LOCK = Path(__file__).resolve().parents[1] / "deployment_lock.py"


def statement(actions, resources):
    return {"Effect": "Allow", "Action": actions, "Resource": resources}


def role_specs():
    trust = {"Version": VERSION, "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": ACCOUNT},
                      "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:*"}},
    }]}
    task = {"Version": VERSION, "Statement": [
        statement(["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:SendMessage"], QUEUES),
    ]}
    execution = {"Version": VERSION, "Statement": [
        statement(["ssm:GetParameters"], PARAMETERS),
        statement(["ecr:GetAuthorizationToken"], "*"),
        statement(["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"], IMAGE_REPOS),
        statement(["logs:CreateLogStream", "logs:PutLogEvents"], LOG_STREAM),
    ]}
    return {"trust": trust, "task": task, "execution": execution}


def simulate_roles(iam):
    specs = role_specs()
    outside_queue = f"arn:aws:sqs:{REGION}:{ACCOUNT}:unowned-control"
    outside_parameter = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/academy/api/env"
    checks = [
        ("task", ["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:SendMessage"], QUEUES, "allowed"),
        ("task", ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:PurgeQueue", "sqs:SetQueueAttributes"], QUEUES, "implicitDeny"),
        ("task", ["sqs:SendMessage", "sqs:GetQueueAttributes"], [outside_queue], "implicitDeny"),
        ("task", ["ssm:GetParameter", "ssm:GetParameters"], PARAMETERS + [outside_parameter], "implicitDeny"),
        ("execution", ["ssm:GetParameters"], PARAMETERS, "allowed"),
        ("execution", ["ssm:GetParameters"], [outside_parameter], "implicitDeny"),
        ("execution", ["ssm:GetParameterHistory", "ssm:GetParametersByPath"], PARAMETERS, "implicitDeny"),
        ("execution", ["sqs:SendMessage"], QUEUES, "implicitDeny"),
        ("execution", ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], IMAGE_REPOS, "allowed"),
        ("execution", ["logs:PutLogEvents"], [LOG_STREAM.replace("*", "api/qa")], "allowed"),
        ("execution", ["iam:PassRole", "ssm:SendCommand", "kms:Decrypt"], ["*"], "implicitDeny"),
    ]
    seen = 0
    for role, actions, arns, expected in checks:
        response = iam.simulate_custom_policy(PolicyInputList=[json.dumps(specs[role])],
                                              ActionNames=actions, ResourceArns=arns, MaxItems=1000)
        answers = {}
        for row in response["EvaluationResults"]:
            by_resource = row.get("ResourceSpecificResults")
            if by_resource:
                for result in by_resource:
                    answers[(row["EvalActionName"].lower(), result["EvalResourceName"])] = result["EvalResourceDecision"]
            else:
                answers[(row["EvalActionName"].lower(), row["EvalResourceName"])] = row["EvalDecision"]
        target = {(action.lower(), arn): expected for action in actions for arn in arns}
        if response.get("IsTruncated") or answers != target:
            raise RuntimeError(f"Unexpected IAM simulation results for {role} {actions}.")
        seen += len(answers)
    return seen


def attributes(kind):
    return {"SqsManagedSseEnabled": "true", "VisibilityTimeout": str(VISIBILITY[kind]),
            "MessageRetentionPeriod": "345600", "ReceiveMessageWaitTimeSeconds": "20"}


def check_queue(sqs, kind, url):
    expected = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/{PREFIX}{kind}"
    if url != expected:
        raise ValueError("Unexpected queue URL.")
    actual = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    tags = sqs.list_queue_tags(QueueUrl=url).get("Tags", {})
    exact = {**attributes(kind), "QueueArn": f"arn:aws:sqs:{REGION}:{ACCOUNT}:{PREFIX}{kind}"}
    if (tags != TAGS or any(actual.get(key) != value for key, value in exact.items())
            or any(actual.get(key) for key in ("Policy", "RedrivePolicy", "RedriveAllowPolicy", "KmsMasterKeyId", "FifoQueue"))):
        raise ValueError(f"Existing queue {kind} differs in ownership, access, or configuration.")


def inventory(sqs):
    response = sqs.list_queues(QueueNamePrefix=PREFIX, MaxResults=1000)
    expected_names = {PREFIX + kind for kind in VISIBILITY}
    urls = {url.rsplit("/", 1)[-1]: url for url in response.get("QueueUrls", [])}
    if response.get("NextToken") or urls.keys() - expected_names:
        raise ValueError("Unexpected queue in dedicated namespace.")
    present = set()
    for kind in VISIBILITY:
        if url := urls.get(PREFIX + kind):
            check_queue(sqs, kind, url)
            present.add(kind)
    return present


def ensure_queues(sqs, assert_locked):
    present = inventory(sqs)
    for kind in VISIBILITY:
        if kind in present:
            continue
        assert_locked()
        # Recheck this exact name under the common release lock. Never reconfigure an existing queue.
        try:
            url = sqs.get_queue_url(QueueName=PREFIX + kind, QueueOwnerAWSAccountId=ACCOUNT)["QueueUrl"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"):
                raise
            url = sqs.create_queue(QueueName=PREFIX + kind, Attributes=attributes(kind), tags=TAGS)["QueueUrl"]
            time.sleep(1)  # SQS requires a one-second wait before first use of a new queue.
        check_queue(sqs, kind, url)
    # ListQueues can lag GetQueueUrl and attributes for a newly created queue.
    deadline = time.monotonic() + 60
    while inventory(sqs) != set(VISIBILITY):
        if time.monotonic() >= deadline:
            raise RuntimeError("Queue namespace readback is incomplete.")
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-spec", action="store_true", help="print the two proposed roles without an AWS call")
    parser.add_argument("--apply-queues", action="store_true", help="create missing owned queues under the shared lock")
    args = parser.parse_args()
    if args.show_spec:
        if args.apply_queues:
            parser.error("select only one operation")
        print(json.dumps({"roleNames": ROLES, **role_specs()}, indent=2))
        return
    if any(value for key, value in os.environ.items() if key.startswith("AWS_ENDPOINT_URL")):
        raise ValueError("AWS endpoint overrides are not supported.")
    session = boto3.Session(region_name=REGION)
    cfg = Config(ignore_configured_endpoint_urls=True, retries={"total_max_attempts": 1})
    if session.client("sts", config=cfg).get_caller_identity()["Account"] != ACCOUNT:
        raise ValueError("Unexpected AWS account.")
    sqs = session.client("sqs", config=cfg)
    count = simulate_roles(session.client("iam", config=cfg))
    present = inventory(sqs)
    print(f"dedicated_queues={len(present)}/4 named_role_policy_simulations={count}")
    if not args.apply_queues:
        return
    owner = "jsw-review-queues-" + secrets.token_hex(8)
    env = {**os.environ, "AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION}
    def lock(action):
        subprocess.run([sys.executable, str(LOCK), action, "--owner", owner,
                        "--table-name", "academy-v1-video-job-lock", "--ttl-seconds", "600"], env=env, check=True)
    lock("acquire")
    try:
        ensure_queues(sqs, lambda: lock("assert-owned"))
        print("dedicated_queues=4/4 account_region_tags_encryption_and_access_verified=true")
    finally:
        lock("release")


if __name__ == "__main__":
    main()
