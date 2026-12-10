"""Register, review and run only the fixed development 1662 recovery under the shared lock."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from .admission import HOST, LOCK, PLAN, REPO, authorize, require
from .document import NAME, ROOT, original_manifest, render
from .retention import RELEASE


REGION = "ap-northeast-2"


def command(*args):
    proc = subprocess.run(args, capture_output=True, timeout=90)
    if proc.returncode:
        # Keep application data and AWS/GitHub response bodies out of the operator log.
        code = re.search(rb"An error occurred \(([A-Za-z0-9._-]+)\)", proc.stderr)
        raise RuntimeError(f"{args[0]} {args[1]} failed: {code[1].decode() if code else proc.returncode}")
    return proc.stdout.decode("utf8").strip()


def aws(service, action, *args):
    output = command("aws", service, action, *args, "--region", REGION, "--output", "json", "--no-cli-pager")
    return json.loads(output or "{}")


def api(path):
    return json.loads(command("gh", "api", f"repos/{REPO}/{path}"))


def assert_lock():
    command(sys.executable, str(ROOT / "scripts/v1/deployment_lock.py"), "assert-owned", "--owner", LOCK)


def verify_target():
    require(aws("sts", "get-caller-identity")["Account"] == "809466760795", "unexpected_account")
    current = api("git/ref/heads/main")["object"]["sha"]
    require(command("git", "-C", str(ROOT), "rev-parse", "HEAD") == current
            and not command("git", "-C", str(ROOT), "status", "--porcelain"), "clean_current_main_required")
    assert_lock()
    manifest = original_manifest()
    release = api("actions/runs/48025952860")
    require((release["head_sha"], release["head_branch"], release["path"], release["run_attempt"], release["conclusion"])
            == (manifest["gitSha"], "main", ".github/workflows/v1-build-and-push-latest.yml", 1, "success"),
            "wrong_live_release")
    command("git", "-C", str(ROOT), "merge-base", "--is-ancestor", manifest["gitSha"], current)
    for repo, entry in manifest["images"].items():
        images = aws("ecr", "describe-images", "--repository-name", repo, "--image-ids",
                     "imageTag=" + entry["tag"])["imageDetails"]
        require(len(images) == 1 and images[0]["imageDigest"] == entry["digest"], "release_digest_changed")
    response = aws("ec2", "describe-instances", "--filters", "Name=instance-state-name,Values=running",
                   "Name=tag:Name,Values=academy-v1-api-development", "Name=tag:Environment,Values=development")
    hosts = [h for row in response["Reservations"] for h in row["Instances"]]
    require(len(hosts) == 1 and hosts[0]["InstanceId"] == HOST, "not_single_original_host")
    host = hosts[0]
    tags = {tag["Key"]: tag["Value"] for tag in host["Tags"]}
    require(tags.get("Project") == "academy" and tags.get("ManagedBy") == "academy-api-development"
            and tags.get("Lifecycle") == "active" and tags.get("ReleaseId") == tags.get("VerifiedReleaseId") == RELEASE,
            "development_identity_changed")
    groups = host["SecurityGroups"]
    require(len(groups) == 1 and groups[0]["GroupName"] == "academy-v1-api-development-sg", "unexpected_group")
    group = aws("ec2", "describe-security-groups", "--group-ids", groups[0]["GroupId"])["SecurityGroups"]
    require(len(group) == 1 and not group[0]["IpPermissions"] and group[0]["VpcId"] == host["VpcId"], "inbound_open")
    return current


def idle():
    sessions = aws("ssm", "describe-sessions", "--state", "Active", "--filters", "key=Target,value=" + HOST,
                   "--query", "length(Sessions)")
    require(sessions == 0, "active_development_session")
    statuses = aws("ssm", "list-commands", "--instance-id", HOST, "--query", "Commands[].Status")
    require(all(status in ("Success", "Cancelled", "Failed", "TimedOut") for status in statuses),
            "active_development_command")
    names = ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed")
    for worker in ("ai", "tools", "messaging"):
        queue = f"academy-v1-development-{worker}-queue"
        url = aws("sqs", "get-queue-url", "--queue-name", queue)["QueueUrl"]
        require(url.endswith("/809466760795/" + queue), "wrong_queue")
        attrs = aws("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names", *names)["Attributes"]
        require(all(attrs.get(name) == "0" for name in names), "development_work_active")


def registered(raw):
    info = aws("ssm", "describe-document", "--name", NAME)["Document"]
    require(info["Owner"] == "809466760795" and info["Name"] == NAME and info["Status"] == "Active"
            and info["DocumentType"] == "Command" and info["HashType"] == "Sha256"
            and info["DocumentVersion"] == info["DefaultVersion"] == info["LatestVersion"] == "1"
            and re.fullmatch("[a-f0-9]{64}", info["Hash"]), "wrong_document_version")
    body = aws("ssm", "get-document", "--name", NAME, "--document-version", "1", "--document-format", "JSON")
    require(json.loads(body["Content"]) == json.loads(raw), "registered_document_differs")
    sharing = aws("ssm", "describe-document-permission", "--name", NAME, "--permission-type", "Share")
    require(not sharing["AccountIds"], "unexpected_document_share")
    return info["Hash"]


def register(raw):
    existing = aws("ssm", "list-documents", "--filters", "Key=Owner,Values=Self", "Key=Name,Values=" + NAME)
    if not any(d["Name"] == NAME for d in existing["DocumentIdentifiers"]):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixed.json"
            path.write_bytes(raw)
            aws("ssm", "create-document", "--name", NAME, "--document-type", "Command",
                "--document-format", "JSON", "--content", "file://" + str(path),
                "--tags", "Key=Environment,Value=development", "Key=Case,Value=1662")
    return registered(raw)


def invoke(stage, review, document):
    require(stage in ("Plan", "Apply", "Inspect"), "unexpected_stage")
    params = {"Stage": [stage], "Review": [review], "DocumentDigest": [document]}
    assert_lock()
    response = aws("ssm", "send-command", "--document-name", NAME, "--document-version", "1",
                   "--document-hash-type", "Sha256", "--document-hash", document, "--instance-ids", HOST,
                   "--parameters", json.dumps(params), "--timeout-seconds", "120",
                   "--comment", "Reviewed recovery of isolated run 48111009694/1 " + stage)
    cid = response["Command"]["CommandId"]
    print(json.dumps({"stage": stage, "command": cid, "document": document}), flush=True)
    deadline = time.monotonic() + 1350
    while time.monotonic() < deadline:
        time.sleep(4)
        inv = aws("ssm", "list-command-invocations", "--command-id", cid, "--instance-id", HOST)["CommandInvocations"]
        if not inv or inv[0]["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
            continue
        result = aws("ssm", "get-command-invocation", "--command-id", cid, "--instance-id", HOST)
        lines = result["StandardOutputContent"].splitlines()
        if result["Status"] != "Success":
            errors = [line for line in lines if re.fullmatch(r"RECOVERY_1662_ERROR [A-Za-z0-9_]{1,75}", line)]
            raise RuntimeError(" ".join(errors) or "document_" + result["Status"])
        rows = [json.loads(line.split(" ", 1)[1]) for line in lines if line.startswith("RECOVERY_1662 ")]
        require(len(rows) == 1 and rows[0]["plan"] == PLAN and rows[0]["stage"] == stage, "wrong_command_result")
        return rows[0]
    raise RuntimeError("inspect_command_before_retry:" + cid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("Register", "Plan", "Apply", "Inspect"))
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--readback", type=Path, required=True)
    parser.add_argument("--original-list", type=Path, required=True)
    parser.add_argument("--review", default="none")
    opts = parser.parse_args()
    current = verify_target()
    raw = render(current, opts.plan.read_bytes(), opts.readback.read_bytes(),
                 json.loads(opts.original_list.read_text(encoding="utf-8-sig")))
    if opts.stage == "Register":
        print(json.dumps({"name": NAME, "version": "1", "plan": PLAN, "document": register(raw)}))
        return
    document = registered(raw)
    if opts.stage == "Apply":
        authorize(opts.review, current, document, read=api)
    else:
        require(opts.review == "none", "review_only_for_apply")
    idle()
    print(json.dumps(invoke(opts.stage, opts.review, document), sort_keys=True))


if __name__ == "__main__":
    main()
