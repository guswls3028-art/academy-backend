"""Invoke the fixed development recovery on the verified replacement host under the shared lock."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from .admission import REPO, require, validate_request, validate_result, verify_approval
from .document import (
    ACCOUNT, HOST, NAME, ORIGINAL_HOST, REGION, RELEASE, RELEASE_RUN, RELEASE_SOURCE, ROOT, render, validate_manifest,
)


FRONTEND = "guswls3028-art/academy-frontend"
FRONTEND_SOURCE = "f4e81ef813648eb4e39533324b25c3bf8db55471"
LOCK_OWNER = "operator-development-1859-51312132544-1"
LOCK_TABLE = "academy-v1-video-job-lock"
DEPLOY_WORKFLOW = "v1-build-and-push-latest.yml"
QUALITY_WORKFLOW = "quality-gate.yml"


def command(*args):
    result = subprocess.run(args, capture_output=True, timeout=90)
    if result.returncode:
        code = re.search(rb"An error occurred \(([A-Za-z0-9._-]+)\)", result.stderr)
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} failed: {code[1].decode() if code else result.returncode}")
    return result.stdout.decode("utf8").strip()


def aws(service, action, *args):
    raw = command("aws", service, action, *args, "--region", REGION, "--output", "json", "--no-cli-pager")
    return json.loads(raw or "{}")


def api(path, repo=REPO):
    return json.loads(command("gh", "api", f"repos/{repo}/{path}"))


def assert_lock():
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or REGION
    require(region == REGION, "wrong_lock_region")
    command(sys.executable, str(ROOT / "scripts/v1/deployment_lock.py"), "assert-owned",
            "--table-name", LOCK_TABLE, "--owner", LOCK_OWNER)


def current_main():
    sha = api("git/ref/heads/main")["object"]["sha"]
    require(command("git", "-C", str(ROOT), "rev-parse", "HEAD") == sha
            and not command("git", "-C", str(ROOT), "status", "--porcelain"), "clean_current_main_required")
    return sha


def release(run_id, source):
    require(run_id == RELEASE_RUN, "wrong_release_run")
    manifest = json.loads((ROOT / "docs/reports/release-manifest.latest.json").read_bytes())
    validate_manifest(manifest)
    run = api(f"actions/runs/{RELEASE_RUN}")
    require(
        (run["id"], run["head_sha"], run["path"], run["run_attempt"], run["head_branch"],
         run["head_repository"]["full_name"], run["status"], run["conclusion"])
        == (RELEASE_RUN, RELEASE_SOURCE, ".github/workflows/" + DEPLOY_WORKFLOW, 1, "main", REPO, "completed", "success")
        and run["event"] in ("push", "workflow_dispatch"), "wrong_release_run",
    )
    command("git", "-C", str(ROOT), "merge-base", "--is-ancestor", RELEASE_SOURCE, source)
    pr = api("pulls/967")
    require(pr["merged"] is True and pr["base"]["ref"] == "main" and pr["merge_commit_sha"] == RELEASE_SOURCE,
            "wrong_release_pr")
    head = pr["head"]["sha"]
    quality = api(f"actions/workflows/{QUALITY_WORKFLOW}/runs?event=pull_request&head_sha={head}")["workflow_runs"]
    require(quality and quality[0]["head_sha"] == head and quality[0]["conclusion"] == "success",
            "missing_product_quality_gate")
    failure = api("actions/runs/51312132544/attempts/1", FRONTEND)
    require(
        (failure["id"], failure["run_attempt"], failure["head_branch"], failure["path"],
         failure["head_repository"]["full_name"], failure["status"], failure["conclusion"])
        == (51312132544, 1, "main", ".github/workflows/" + QUALITY_WORKFLOW, FRONTEND, "completed", "failure")
        and failure["head_sha"] == FRONTEND_SOURCE,
        "unexpected_original_frontend_run",
    )
    for repo, image in manifest["images"].items():
        images = aws("ecr", "describe-images", "--repository-name", repo,
                     "--image-ids", "imageTag=" + image["tag"])["imageDetails"]
        require(len(images) == 1 and images[0]["imageDigest"] == image["digest"], "release_digest_changed")
    return manifest


def instances(*filters):
    response = aws("ec2", "describe-instances", "--filters", *filters)
    return [host for row in response["Reservations"] for host in row["Instances"]]


def original_terminated():
    old = instances("Name=instance-id,Values=" + ORIGINAL_HOST)
    if old:
        require(len(old) == 1 and old[0]["InstanceId"] == ORIGINAL_HOST
                and old[0]["State"]["Name"] == "terminated", "original_host_not_terminated")
        return
    # EC2 eventually expires terminated rows. An empty search alone cannot establish termination.
    events = aws("cloudtrail", "lookup-events", "--lookup-attributes",
                 "AttributeKey=ResourceName,AttributeValue=" + ORIGINAL_HOST)["Events"]
    for event in events:
        if event["EventName"] != "TerminateInstances":
            continue
        record = json.loads(event["CloudTrailEvent"])
        if (record.get("eventSource") != "ec2.amazonaws.com" or record.get("eventName") != "TerminateInstances"
                or record.get("recipientAccountId") != ACCOUNT or record.get("awsRegion") != REGION
                or record.get("errorCode") or not record.get("responseElements")):
            continue
        for item in record["responseElements"]["instancesSet"]["items"]:
            if item["instanceId"] == ORIGINAL_HOST and item["currentState"]["name"] in ("shutting-down", "terminated"):
                return
    raise RuntimeError("original_termination_not_proven")


def verify_host():
    hosts = instances("Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down",
                      "Name=tag:Name,Values=academy-v1-api-development")
    require(len(hosts) == 1 and hosts[0]["InstanceId"] == HOST
            and hosts[0]["State"]["Name"] == "running", "development_host_not_unique")
    host = hosts[0]
    tags = {t["Key"]: t["Value"] for t in host["Tags"]}
    require(tags.get("Project") == "academy" and tags.get("Environment") == "development"
            and tags.get("ManagedBy") == "academy-api-development" and tags.get("Lifecycle") == "active"
            and tags.get("VerifiedReleaseId") == tags.get("ReleaseId") == RELEASE, "wrong_development_identity")
    groups = host["SecurityGroups"]
    require(len(groups) == 1 and groups[0]["GroupName"] == "academy-v1-api-development-sg", "wrong_security_group")
    security = aws("ec2", "describe-security-groups", "--group-ids", groups[0]["GroupId"])["SecurityGroups"]
    require(len(security) == 1 and security[0]["VpcId"] == host["VpcId"] and not security[0]["IpPermissions"],
            "development_ingress_open")
    protection = aws("ec2", "describe-instance-attribute", "--instance-id", HOST, "--attribute", "disableApiTermination")
    require(protection["DisableApiTermination"]["Value"] is True, "host_unprotected")


def idle():
    # GitHub's workflow concurrency group does not span the frontend and backend repositories.
    for repo, workflow in ((FRONTEND, QUALITY_WORKFLOW), (REPO, DEPLOY_WORKFLOW)):
        for status in ("in_progress", "queued", "waiting", "pending", "requested"):
            runs = api(f"actions/workflows/{workflow}/runs?branch=main&status={status}&per_page=1", repo)
            require(runs["total_count"] == 0 and runs["workflow_runs"] == [], "development_release_busy")
    for worker in ("ai", "tools", "messaging"):
        queue = f"academy-v1-development-{worker}-queue"
        url = aws("sqs", "get-queue-url", "--queue-name", queue)["QueueUrl"]
        require(url.endswith(f"/{ACCOUNT}/{queue}"), "wrong_queue")
        names = ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed")
        attrs = aws("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names", *names)["Attributes"]
        require(all(attrs.get(key) == "0" for key in names), "development_work_active")
    commands = aws("ssm", "list-commands", "--instance-id", HOST, "--query", "Commands[].Status")
    require(isinstance(commands, list) and all(s in ("Success", "Cancelled", "Failed", "TimedOut") for s in commands),
            "active_development_command")
    sessions = aws("ssm", "describe-sessions", "--state", "Active", "--filters", "key=Target,value=" + HOST,
                   "--query", "length(Sessions)")
    require(sessions == 0, "active_development_session")


def registered(raw):
    info = aws("ssm", "describe-document", "--name", NAME)["Document"]
    require(info["Name"] == NAME and info["Owner"] == ACCOUNT and info["Status"] == "Active"
            and info["DocumentType"] == "Command" and info["HashType"] == "Sha256"
            and info["DocumentVersion"] == info["DefaultVersion"] == info["LatestVersion"] == "1"
            and re.fullmatch("[a-f0-9]{64}", info["Hash"]), "wrong_document_version")
    content = aws("ssm", "get-document", "--name", NAME, "--document-version", "1", "--document-format", "JSON")
    require(json.loads(content["Content"]) == json.loads(raw), "registered_document_differs")
    share = aws("ssm", "describe-document-permission", "--name", NAME, "--permission-type", "Share")
    require(not share["AccountIds"], "unexpected_document_share")
    return info["Hash"]


def register(raw):
    existing = aws("ssm", "list-documents", "--filters", "Key=Owner,Values=Self", "Key=Name,Values=" + NAME)
    if not any(row["Name"] == NAME for row in existing["DocumentIdentifiers"]):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixed.json"
            path.write_bytes(raw)
            aws("ssm", "create-document", "--name", NAME, "--document-type", "Command", "--document-format", "JSON",
                "--content", "file://" + str(path), "--tags", "Key=Environment,Value=development", "Key=Case,Value=1859")
    return registered(raw)


def invoke(stage, plan, review, document):
    validate_request(stage, plan, document, review)
    params = {"Stage": [stage], "Review": [review], "Plan": [plan], "DocumentDigest": [document]}
    assert_lock()
    sent = aws("ssm", "send-command", "--document-name", NAME, "--document-version", "1",
               "--document-hash-type", "Sha256", "--document-hash", document, "--instance-ids", HOST,
               "--parameters", json.dumps(params), "--timeout-seconds", "120",
               "--comment", "Isolated frontend recovery 51312132544/1 " + stage)
    cid = sent["Command"]["CommandId"]
    print(json.dumps({"stage": stage, "command": cid, "document": document}), flush=True)
    deadline = time.monotonic() + 750
    while time.monotonic() < deadline:
        time.sleep(4)
        inv = aws("ssm", "list-command-invocations", "--command-id", cid, "--instance-id", HOST)["CommandInvocations"]
        if not inv or inv[0]["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
            continue
        result = aws("ssm", "get-command-invocation", "--command-id", cid, "--instance-id", HOST)
        lines = result["StandardOutputContent"].splitlines()
        if result["Status"] != "Success":
            errors = [line for line in lines if re.fullmatch("OPERATOR_1859_ERROR [A-Za-z0-9_]{1,90}", line)]
            raise RuntimeError(" ".join(errors) or "document_" + result["Status"])
        require(result["CommandId"] == cid and result["DocumentName"] == NAME and result["DocumentVersion"] == "1"
                and result["InstanceId"] == HOST and result["ResponseCode"] == 0, "different_invocation")
        rows = [json.loads(line.split(" ", 1)[1]) for line in lines if line.startswith("OPERATOR_1859 ")]
        require(len(rows) == 1, "wrong_result_count")
        return {"command": cid, "document": document, "result": validate_result(rows[0], stage, plan)}
    raise RuntimeError("inspect_command_before_retry:" + cid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("Register", "Plan", "Apply", "Inspect"))
    parser.add_argument("--release-run", type=int, default=RELEASE_RUN)
    parser.add_argument("--plan", default="none")
    parser.add_argument("--review", default="none")
    args = parser.parse_args()
    require(aws("sts", "get-caller-identity")["Account"] == ACCOUNT, "wrong_operator_account")
    source = current_main()
    assert_lock()
    raw = render(source, release(args.release_run, source))
    original_terminated()
    verify_host()
    if args.stage == "Register":
        require(args.review == args.plan == "none", "unexpected_registration_parameters")
        idle()
        require(current_main() == source, "main_changed")
        assert_lock()
        print(json.dumps({"name": NAME, "version": "1", "document": register(raw)}))
        return
    document = registered(raw)
    validate_request(args.stage, args.plan, document, args.review)
    if args.stage == "Apply":
        verify_approval(args.review, source, args.plan, document, read=api)
    idle()
    require(current_main() == source, "main_changed")
    verify_host()
    result = invoke(args.stage, args.plan, args.review, document)
    assert_lock()
    verify_host()
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
