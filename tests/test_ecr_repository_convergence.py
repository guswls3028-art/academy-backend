import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest


SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "converge_ecr_repositories.py"
SPEC = importlib.util.spec_from_file_location("converge_ecr_repositories", SCRIPT)
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)

NAMES = ("academy-base", "academy-api", "academy-video-worker", "academy-messaging-worker",
         "academy-ai-worker-cpu", "academy-tools-worker")
BATCH = ["describe-repositories", "--repository-names", *NAMES]
NOT_FOUND = "An error occurred (RepositoryNotFoundException) when calling the DescribeRepositories operation"


def inventory(*names):
    return {"repositories": [
        {"repositoryName": name, "imageTagMutability": "IMMUTABLE_WITH_EXCLUSION",
         "imageTagMutabilityExclusionFilters": [{"filterType": "WILDCARD", "filter": "latest"}],
         "imageScanningConfiguration": {"scanOnPush": True}}
        for name in names
    ]}


def record_cli(monkeypatch, *responses):
    calls = []
    replies = iter(responses)

    def run(command, **kwargs):
        assert command[:2] == ["aws", "ecr"]
        assert command[-4:] == ["--region", "ap-northeast-2", "--output", "json"]
        calls.append(command[2:-4])
        reply = next(replies)
        if isinstance(reply, str):
            return CompletedProcess(command, 254, "", reply)
        return CompletedProcess(command, 0, json.dumps(reply), "")

    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    monkeypatch.setattr(controller.subprocess, "run", run)
    return calls


def test_matching_configuration_takes_one_named_read(monkeypatch):
    calls = record_cli(monkeypatch, inventory(*reversed(NAMES)))
    controller.converge()
    assert calls == [BATCH]


@pytest.mark.parametrize(("fields", "action", "settings"), [
    ({"imageScanningConfiguration": {"scanOnPush": False}},
     "put-image-scanning-configuration", ["--image-scanning-configuration", "scanOnPush=true"]),
    ({"imageTagMutability": "MUTABLE"}, "put-image-tag-mutability", list(controller.TAG_SETTINGS)),
    ({"imageTagMutabilityExclusionFilters": [{"filterType": "WILDCARD", "filter": "*"}]},
     "put-image-tag-mutability", list(controller.TAG_SETTINGS)),
])
def test_only_drifted_setting_is_written_and_all_six_are_rechecked(monkeypatch, fields, action, settings):
    first = inventory(*NAMES)
    first["repositories"][1].update(fields)
    calls = record_cli(monkeypatch, first, {}, inventory(*NAMES))
    controller.converge()
    assert calls == [BATCH, [action, "--repository-name", "academy-api", *settings], BATCH]


def test_missing_repository_is_identified_created_and_rechecked(monkeypatch):
    missing = "academy-video-worker"
    reads = [NOT_FOUND if name == missing else inventory(name) for name in NAMES]
    calls = record_cli(monkeypatch, NOT_FOUND, *reads, {}, inventory(*NAMES))
    controller.converge()
    assert calls == [
        BATCH, *(["describe-repositories", "--repository-names", name] for name in NAMES),
        ["create-repository", "--repository-name", missing, *controller.TAG_SETTINGS, *controller.SCAN_SETTINGS],
        BATCH,
    ]


@pytest.mark.parametrize("names", [NAMES[:-1], (*NAMES[:-1], NAMES[0]), (*NAMES[:-1], "other")])
def test_mismatched_success_response_stops_before_writes(monkeypatch, names):
    calls = record_cli(monkeypatch, inventory(*names))
    with pytest.raises(RuntimeError, match="different set"):
        controller.converge()
    assert calls == [BATCH]


@pytest.mark.parametrize("first_replies", [[], [NOT_FOUND, NOT_FOUND]])
def test_denied_read_cannot_trigger_writes(monkeypatch, first_replies):
    denied = "An error occurred (AccessDeniedException) when calling the DescribeRepositories operation"
    calls = record_cli(monkeypatch, *first_replies, denied)
    with pytest.raises(RuntimeError, match="AccessDeniedException"):
        controller.converge()
    assert all(command[0] == "describe-repositories" for command in calls)


def test_policy_still_drifted_after_successful_write_blocks_build(monkeypatch):
    incorrect = inventory(*NAMES)
    incorrect["repositories"][0]["imageScanningConfiguration"] = {"scanOnPush": "false"}
    calls = record_cli(monkeypatch, incorrect, {}, incorrect)
    with pytest.raises(RuntimeError, match="still differs.*academy-base"):
        controller.converge()
    assert len(calls) == 3
    assert calls[-1] == BATCH
