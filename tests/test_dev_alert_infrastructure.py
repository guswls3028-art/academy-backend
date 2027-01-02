"""Use the deployed command text, with synthetic AWS and Docker adapters."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.v1.dev_alert_clock import bundle, clock_stack, clock_state

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "000000000000"


def test_lambda_files_are_readable_by_the_runtime():
    member = bundle.member("runner.py")
    assert member.create_system == 3
    assert member.external_attr >> 16 == 0o100644


@pytest.mark.parametrize("mode,enabled,armed", [
    ("paused", False, False), ("live", True, False), ("monitored", True, True),
])
def test_clock_contract(mode, enabled, armed):
    resources = clock_stack.template(ACCOUNT, "code", "sha.zip", "b"*64, "enabled", mode)["Resources"]
    rules = [res["Properties"] for res in resources.values() if res["Type"] == "AWS::Events::Rule"]
    assert {r["ScheduleExpression"] for r in rules} == {"cron(0/5 * * * ? *)", "cron(2 * * * ? *)"}
    assert len(rules) == 2
    for rule in rules:
        assert len(rule["Targets"]) == 1
        assert rule["Targets"][0]["Arn"] == {"Fn::GetAtt": ["Runner", "Arn"]}
        assert (rule["State"] == "ENABLED") is enabled
    for label in ("Fast", "Full"):
        permission = resources[label+"Permission"]["Properties"]
        assert permission["Principal"] == "events.amazonaws.com"
        assert permission["SourceArn"] == (
            f"arn:aws:events:ap-northeast-2:{ACCOUNT}:rule/academy-v1-dev-alerts-{label.lower()}")
        assert "SourceAccount" not in permission
        alarm = resources[label+"Silence"]["Properties"]
        assert alarm["TreatMissingData"] == "breaching"
        assert alarm["ActionsEnabled"] is armed
        assert alarm["MetricName"] == label + "Success"
    policy = resources["ClockRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    assert "AWS-RunShellScript" not in json.dumps(policy)
    assert [p["Resource"] for p in policy if "sns:Publish" in p["Action"]] == [
        f"arn:aws:sns:ap-northeast-2:{ACCOUNT}:academy-ops-alerts"]
    db = next(p for p in policy if p["Action"] == "dynamodb:UpdateItem")
    assert db["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [clock_state.LEASE]
    assert "dynamodb:PutItem" not in json.dumps(policy)
    assert clock_state.TABLE in db["Resource"]
    assert "ssm:GetParameter" not in json.dumps(policy)


def test_release_replica_follows_verified_manifest_and_manual_has_no_timer():
    def workflow(name):
        return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert set(workflow("dev-alerts-cron.yml")["on"]) == {"workflow_dispatch"}
    steps = workflow("v1-build-and-push-latest.yml")["jobs"]["verify-deployment"]["steps"]
    promote = next(i for i, s in enumerate(steps) if "git push origin HEAD:main" in s.get("run", ""))
    assert "release_item" in steps[promote+1]["run"]
    assert "release-manifest.latest.json" in steps[promote+1]["run"]


@pytest.mark.skipif(os.name == "nt", reason="Runs in Linux CI with POSIX sh")
@pytest.mark.parametrize("operation", ["fast", "full", "dry", "--probe", "--claim", "--ack " + "a"*32])
def test_scoped_command(operation, tmp_path):
    document = clock_stack.command_document(ACCOUNT)
    digest = "sha256:" + "e"*64
    args = {"ImageDigest": digest, "PublicKey": "A"*392 if operation in ("--probe", "--claim") else "none",
            "Operation": operation}
    script = document["mainSteps"][0]["inputs"]["runCommand"][0]
    for k, v in args.items():
        pattern = document["parameters"][k]["allowedPattern"]
        assert re.fullmatch(pattern, v)
        assert not re.fullmatch(pattern, v + "'; exit 0")
        script = script.replace("{{ " + k + " }}", v)
    assert "{{ " not in script
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$@" >> calls\nif [ "$1" = run ]; then cat > input; fi\n')
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    script = 'aws() { echo \'{\"SYNTHETIC\":\"test\"}\'; }\n' + script.replace("/opt/api.env", "fake.env")
    subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True, env=env, stdin=subprocess.DEVNULL)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert sum(c.startswith("run ") for c in calls) == 1
    assert f"{ACCOUNT}.dkr.ecr.ap-northeast-2.amazonaws.com/academy-api@{digest}" in calls[-1]
    if operation.startswith("--"):
        assert calls[-1].endswith("python manage.py developer_mail " + operation)
    else:
        assert calls[-1].endswith({"fast": "false false", "full": "false true", "dry": "true true"}[operation])
        assert "recover_homework_progress" in (tmp_path / "input").read_text()
