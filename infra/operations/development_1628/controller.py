"""Register and invoke the fixed development operator document under the existing deployment lock."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from .admission import REPO, require, verify_approval
from .document import HERE, HOST, RELEASE_PR, render, validate_manifest


ROOT = HERE.parents[2]
NAME = "academy-development-1628-reviewed-recovery"
LOCK_OWNER = "operator-development-1628-47231040503-1"
REGION = "ap-northeast-2"


def cmd(args, *, json_result=False):
    proc = subprocess.run(args, capture_output=True, timeout=90)
    require(proc.returncode == 0, f"{Path(args[0]).name}_{args[1]}_failed")
    text = proc.stdout.decode("utf8").strip()
    return json.loads(text) if json_result else text


def api(path):
    return cmd(["gh", "api", f"repos/{REPO}/{path}"], json_result=True)


def aws(service, action, *args):
    return cmd(
        ["aws", service, action, *args, "--region", REGION, "--output", "json", "--no-cli-pager"], json_result=True
    )


def release(run_id):
    manifest = json.loads((ROOT / "docs/reports/release-manifest.latest.json").read_text(encoding="utf8"))
    validate_manifest(manifest)
    source = manifest["gitSha"]
    pr = api(f"pulls/{RELEASE_PR}")
    run = api(f"actions/runs/{run_id}")
    require(
        pr["merged"] is True
        and pr["base"]["ref"] == "main"
        and pr["merge_commit_sha"] == source
        and run["event"] in ("push", "workflow_dispatch")
        and (run["path"], run["head_branch"], run["head_sha"], run["status"], run["conclusion"])
        == (".github/workflows/v1-build-and-push-latest.yml", "main", source, "completed", "success")
        and manifest["releaseImageTag"] == f"sha-{source}-run-{run_id}-{run['run_attempt']}",
        "wrong_release_run",
    )
    cmd(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", source, "HEAD"])
    cmd(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", "d2e551238847517abc79170cf75df919abc27322", source])
    quality = api(f"actions/workflows/quality-gate.yml/runs?event=pull_request&head_sha={pr['head']['sha']}")
    require(
        quality["workflow_runs"]
        and quality["workflow_runs"][0]["head_sha"] == pr["head"]["sha"]
        and quality["workflow_runs"][0]["conclusion"] == "success",
        "missing_product_quality_gate",
    )
    for repo, image in manifest["images"].items():
        actual = aws(
            "ecr",
            "describe-images",
            "--repository-name",
            repo,
            "--image-ids",
            "imageTag=" + image["tag"],
        )
        require(
            len(actual["imageDetails"]) == 1 and actual["imageDetails"][0]["imageDigest"] == image["digest"],
            "ecr_digest_changed",
        )
    return manifest


def active_instance(expected_release):
    response = aws(
        "ec2",
        "describe-instances",
        "--filters",
        "Name=instance-state-name,Values=running",
        "Name=tag:Name,Values=academy-v1-api-development",
        "Name=tag:Environment,Values=development",
        "Name=tag:ManagedBy,Values=academy-api-development",
        "Name=tag:Lifecycle,Values=active",
    )
    hosts = [i for r in response["Reservations"] for i in r["Instances"]]
    require(len(hosts) == 1, "development_host_not_unique")
    host = hosts[0]
    tags = {t["Key"]: t["Value"] for t in host["Tags"]}
    require(
        tags.get("VerifiedReleaseId") == tags.get("ReleaseId") == expected_release,
        "active_development_image_unverified",
    )
    groups = host["SecurityGroups"]
    require(
        tags.get("Project") == "academy"
        and len(groups) == 1
        and groups[0]["GroupName"] == "academy-v1-api-development-sg",
        "host_outside_isolated_boundary",
    )
    network = aws("ec2", "describe-security-groups", "--group-ids", groups[0]["GroupId"])["SecurityGroups"]
    require(
        len(network) == 1 and network[0]["VpcId"] == host["VpcId"] and not network[0]["IpPermissions"],
        "development_inbound_boundary_changed",
    )
    require(host["InstanceId"] == HOST, "unreviewed_development_instance")
    return host["InstanceId"]


def registered(raw):
    info = aws("ssm", "describe-document", "--name", NAME)["Document"]
    require(
        info["Owner"] == "809466760795"
        and info["DocumentType"] == "Command"
        and info["Status"] == "Active"
        and info["HashType"] == "Sha256"
        and info["DocumentVersion"] == info["DefaultVersion"] == info["LatestVersion"] == "1",
        "unexpected_document_identity",
    )
    content = aws("ssm", "get-document", "--name", NAME, "--document-version", "1", "--document-format", "JSON")
    require(json.loads(content["Content"]) == json.loads(raw), "registered_source_differs")
    share = aws("ssm", "describe-document-permission", "--name", NAME, "--permission-type", "Share")
    require(not share["AccountIds"], "operator_document_shared")
    return info["Hash"]


def invoke(instance, stage, plan, review, document_hash):
    params = {"Stage": [stage], "Plan": [plan], "DocumentDigest": [document_hash], "Review": [review]}
    sent = aws(
        "ssm",
        "send-command",
        "--document-name",
        NAME,
        "--document-version",
        "1",
        "--document-hash-type",
        "Sha256",
        "--document-hash",
        document_hash,
        "--instance-ids",
        instance,
        "--parameters",
        json.dumps(params),
        "--timeout-seconds",
        "300",
        "--comment",
        f"Scoped development 1628 {stage}",
    )
    cid = sent["Command"]["CommandId"]
    print(json.dumps({"stage": stage, "command": cid}), flush=True)
    for _ in range(90):
        time.sleep(3)
        inv = aws("ssm", "list-command-invocations", "--command-id", cid, "--instance-id", instance)[
            "CommandInvocations"
        ]
        if not inv or inv[0]["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
            continue
        result = aws("ssm", "get-command-invocation", "--command-id", cid, "--instance-id", instance)
        if result["Status"] != "Success":
            errors = [
                v
                for v in result["StandardOutputContent"].splitlines()
                if re.fullmatch(r"OPERATOR_1628_ERROR [a-zA-Z0-9_]+", v)
            ]
            raise RuntimeError(" ".join(errors) or f"fixed_document_{result['Status']}")
        rows = [
            json.loads(v[len("OPERATOR_1628 ") :])
            for v in result["StandardOutputContent"].splitlines()
            if v.startswith("OPERATOR_1628 ")
        ]
        require(len(rows) == 1 and rows[0]["stage"] == stage, "missing_scoped_result")
        return {"command": cid, "document": document_hash, "result": rows[0]}
    raise RuntimeError(f"operation_state_unknown:{cid}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("Register", "Plan", "Apply", "Inspect"))
    parser.add_argument("--release-run", required=True, type=int)
    parser.add_argument("--plan", default="none")
    parser.add_argument("--review", default="none")
    opts = parser.parse_args()
    require(opts.plan == "none" or re.fullmatch("[a-f0-9]{64}", opts.plan), "invalid_plan_argument")
    require(opts.review == "none" or re.fullmatch("[1-9][0-9]{0,19}", opts.review), "invalid_review_argument")
    require(aws("sts", "get-caller-identity")["Account"] == "809466760795", "wrong_operator_account")
    current = api("git/ref/heads/main")["object"]["sha"]
    require(
        cmd(["git", "-C", str(ROOT), "rev-parse", "HEAD"]) == current
        and not cmd(["git", "-C", str(ROOT), "status", "--porcelain"]),
        "controller_not_clean_current_main",
    )
    cmd([sys.executable, str(ROOT / "scripts/v1/deployment_lock.py"), "assert-owned", "--owner", LOCK_OWNER])
    manifest = release(opts.release_run)
    raw = render(current, manifest)
    host = active_instance(manifest["releaseImageTag"])
    if opts.stage == "Register":
        matches = aws("ssm", "list-documents", "--filters", f"Key=Name,Values={NAME}", "Key=Owner,Values=Self")
        if not any(row["Name"] == NAME for row in matches["DocumentIdentifiers"]):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "document.json"
                path.write_bytes(raw)
                aws(
                    "ssm",
                    "create-document",
                    "--name",
                    NAME,
                    "--document-type",
                    "Command",
                    "--document-format",
                    "JSON",
                    "--content",
                    "file://" + str(path),
                    "--tags",
                    "Key=Environment,Value=development",
                    "Key=Case,Value=1628",
                )
        print(json.dumps({"document": NAME, "version": "1", "hash": registered(raw)}))
        return
    doc_hash = registered(raw)
    if opts.stage == "Apply":
        verify_approval(opts.review, current, opts.plan, doc_hash, read=api)
    require(not aws("ssm", "describe-sessions", "--state", "Active", "--filters",
                    "key=Target,value=" + HOST, "--query", "length(Sessions)"), "active_development_session")
    cmd([sys.executable, str(ROOT / "scripts/v1/deployment_lock.py"), "assert-owned", "--owner", LOCK_OWNER])
    print(json.dumps(invoke(host, opts.stage, opts.plan, opts.review, doc_hash)))


if __name__ == "__main__":
    main()
