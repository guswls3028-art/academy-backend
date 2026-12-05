"""Run the bounded dev browser scenario, then read and clean only its recorded objects."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

from deploy import TAG, network, receipt, secret, task_definition
from foundation import CLUSTER, LOG
from stacks import locked, session
from video_foundation import private_cache

ROOT = Path(__file__).resolve().parent


def run_browser(aws, artifact, args):
    expected = args.frontend_version
    if not expected or not re.fullmatch("[a-f0-9]{40}", expected) or not args.frontend:
        raise ValueError("Provide the exact frontend version and a frontend dependency directory.")
    ecs = aws.client("ecs")
    if not args.ai_task or not args.tools_task:
        raise ValueError("Identify the exact healthy AI and Tools rehearsal tasks.")
    api_service = ecs.describe_services(cluster=CLUSTER, services=[CLUSTER])["services"][0]
    deployments = api_service["deployments"]
    if len(deployments) != 1 or deployments[0].get("rolloutState") != "COMPLETED":
        raise RuntimeError("The public review API rollout has not completed.")
    api_tasks = ecs.list_tasks(cluster=CLUSTER, serviceName=CLUSTER, desiredStatus="RUNNING")["taskArns"]
    if len(api_tasks) != 1:
        raise RuntimeError("The review API is not serving from its single stable task.")
    for kind, arn in (("ai", args.ai_task), ("tools", args.tools_task), ("api", api_tasks[0])):
        task = ecs.describe_tasks(cluster=CLUSTER, tasks=[arn])["tasks"][0]
        service = CLUSTER if kind == "api" else CLUSTER + "-" + kind
        expected_td = f":task-definition/{service}:"
        consumer = next(c for c in task["containers"] if c["name"] == kind)
        image = artifact["images"][kind]
        if (task["lastStatus"] != "RUNNING" or task["healthStatus"] != "HEALTHY"
                or expected_td not in task["taskDefinitionArn"]
                or not consumer["image"].endswith(f"/{image['repository']}@{image['digest']}")
                or consumer.get("imageDigest") != image["digest"]):
            raise RuntimeError(f"The {kind} task has not passed its candidate digest and health checks.")
    param = aws.client("ssm").get_parameter(Name="/academy/jsw-review/demo-accounts", WithDecryption=True)["Parameter"]
    accounts = json.loads(param["Value"])
    if param["Type"] != "SecureString" or accounts["owner"] != "academy/jsw-review/demo-accounts/v1":
        raise RuntimeError("Unexpected dedicated review accounts.")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "LOCALAPPDATA", "APPDATA",
                                                                  "USERPROFILE", "TEMP", "TMP", "HOME", "DISPLAY",
                                                                  "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES"}}
    env["JSW_BROWSER_PASSWORD"] = accounts["teacher"]
    env["JSW_STUDENT_PASSWORD"] = accounts["student"]
    subprocess.run(["node", str(ROOT / "ai_tools_browser.mjs"), args.frontend, str(args.receipt.resolve()), expected],
                   check=True, env=env)


def check_acknowledgements(aws, evidence):
    logs = aws.client("logs")
    start = int(evidence["scenario"].rsplit("-", 1)[1])
    pending = {job_id: ("tools" if job_type == "ppt_generation" else "ai")
               for job_id, job_type, _ in evidence["jobs"]}
    deadline = time.monotonic() + 60
    while pending:
        for job_id, kind in list(pending.items()):
            pages = logs.get_paginator("filter_log_events").paginate(
                logGroupName=f"{LOG}/{kind}", startTime=start,
                filterPattern=f'"AI_JOB_SQS_ACK" "job_id={job_id}"')
            for page in pages:
                for event in page["events"]:
                    ack = re.search(r"AI_JOB_SQS_ACK \| job_id=([\w-]+) \| queue=([\w-]+) \| message_id=([\w-]+)", event["message"])
                    if ack and ack[1] == job_id and ack[2] == "academy-v1-development-jsw-review-" + kind:
                        pending.pop(job_id, None)
        if pending:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Missing exact consumer acknowledgements for {sorted(pending)}.")
            time.sleep(4)


def run_readback(aws, artifact, args):
    evidence = json.loads(args.receipt.read_text(encoding="utf-8"))
    if not re.fullmatch(r"qa-jsw-ai-tools-[0-9]{13}", evidence["marker"]):
        raise ValueError("Not a dedicated browser receipt.")
    evidence_path = args.receipt.with_suffix(".verified.json")
    if args.action == "cleanup":
        verified = json.loads(evidence_path.read_text(encoding="utf-8"))
        if verified["scenario"] != evidence["marker"]:
            raise ValueError("The cleanup evidence belongs to another scenario.")
        evidence.update(verifiedJobs=[j[0] for j in verified["jobs"]], verifiedR2Digest=verified["r2_digest"])
    config = task_definition(aws, artifact)
    config["family"] = CLUSTER + "-ai-tools-qa"
    config["containerDefinitions"] = [c for c in config["containerDefinitions"] if c["name"] != "connector"]
    api = next(c for c in config["containerDefinitions"] if c["name"] == "api")
    api.pop("healthCheck")
    api["secrets"] = [s for s in api["secrets"] if s["name"] != "JSW_ORIGIN_TOKEN"]
    cache_env, parameter = private_cache(aws)
    if parameter != "/academy/jsw-review/redis-password":
        raise ValueError("Unexpected review cache credential scope.")
    api["secrets"].append(secret("REDIS_PASSWORD", "redis-password"))
    api["environment"].extend({"name": k, "value": v} for k, v in cache_env.items())
    # Load the reviewed configuration without launching its web server.
    source = (ROOT / "api_runtime.py").read_text(encoding="utf-8")
    program = (
        "import django,os,time\nfrom django.db import connection,OperationalError\n"
        f"environment={{'__name__':'review_api_config'}}\nexec({source!r},environment)\n"
        "environment['configure']()\ndjango.setup()\n"
        "for attempt in range(30):\n"
        " try:\n  connection.ensure_connection()\n  break\n"
        " except OperationalError:\n  if attempt==29: raise\n  time.sleep(1)\n"
        "from django.core.management import call_command\n"
        "call_command('check_jsw_review_runtime',production_db=os.environ['PRODUCTION_DB_NAME'])\n"
    )
    program += (ROOT / "ai_tools_readback.py").read_text(encoding="utf-8")
    program += f"\ncheck_receipt({evidence!r}, remove={args.action == 'cleanup'!r})\n"
    api["command"] = [program]
    ecs = aws.client("ecs")
    with locked("document-qa-" + args.action) as guard:
        guard()
        td = ecs.register_task_definition(**config)["taskDefinition"]["taskDefinitionArn"]
        guard()
        response = ecs.run_task(cluster=CLUSTER, taskDefinition=td, launchType="FARGATE", platformVersion="1.4.0",
                                networkConfiguration=network(aws), startedBy="jsw-document-qa", tags=TAG, count=1)
        if response["failures"] or len(response["tasks"]) != 1:
            raise RuntimeError("Dedicated verification placement failed.")
    arn = response["tasks"][0]["taskArn"]
    print("Dedicated QA task", arn, flush=True)
    logs = aws.client("logs")
    stream = api["logConfiguration"]["options"]["awslogs-stream-prefix"] + "/api/" + arn.rsplit("/", 1)[1]
    deadline = time.monotonic() + 240
    record = None
    cleanup = False
    try:
        while time.monotonic() < deadline:
            state = ecs.describe_tasks(cluster=CLUSTER, tasks=[arn])["tasks"][0]
            try:
                entries = logs.get_log_events(logGroupName=LOG, logStreamName=stream, startFromHead=True)["events"]
            except logs.exceptions.ResourceNotFoundException:
                entries = []
            for item in entries:
                message = item["message"].strip()
                if message.startswith("REVIEW_EVIDENCE "):
                    record = json.loads(message.split(" ", 1)[1])
                if message.startswith("REVIEW_CLEANUP " + evidence["marker"] + " "):
                    cleanup = True
            entry = next((c for c in state["containers"] if c["name"] == "api"), {})
            if entry.get("exitCode", 0) != 0:
                raise RuntimeError(f"Dedicated {args.action} failed; inspect the exact QA stream {stream}.")
            if entry.get("exitCode") == 0 and record and (args.action != "cleanup" or cleanup):
                print("Verified", json.dumps(record, sort_keys=True), flush=True)
                if args.action == "inspect":
                    check_acknowledgements(aws, record)
                    evidence_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
                else:
                    print("Exact synthetic DB, R2, Redis and refresh-token cleanup verified.", flush=True)
                return
            time.sleep(5)
        raise TimeoutError("Dedicated verification did not produce its required receipt.")
    finally:
        state = ecs.describe_tasks(cluster=CLUSTER, tasks=[arn])["tasks"][0]
        if state["startedBy"] == "jsw-document-qa" and state["taskDefinitionArn"] == td:
            with locked("document-qa-retire") as guard:
                guard()
                if state["lastStatus"] != "STOPPED" and state["desiredStatus"] != "STOPPED":
                    ecs.stop_task(cluster=CLUSTER, task=arn, reason="Finished dedicated synthetic document verification")
                guard()
                ecs.deregister_task_definition(taskDefinition=td)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("browser", "inspect", "cleanup"))
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--frontend")
    parser.add_argument("--frontend-version")
    parser.add_argument("--ai-task")
    parser.add_argument("--tools-task")
    args = parser.parse_args()
    artifact, pr = receipt(args.run)
    if artifact["sourceSha"] != pr["headRefOid"]:
        raise ValueError("Use the current complete development candidate.")
    aws = session()
    if args.action == "browser":
        run_browser(aws, artifact, args)
    else:
        run_readback(aws, artifact, args)
