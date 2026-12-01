"""Verify the six release repositories and repair drift under the deployment lock."""

import json
import os
import re
import subprocess


REPOSITORIES = (
    "academy-base",
    "academy-api",
    "academy-video-worker",
    "academy-messaging-worker",
    "academy-ai-worker-cpu",
    "academy-tools-worker",
)
TAG_SETTINGS = (
    "--image-tag-mutability", "IMMUTABLE_WITH_EXCLUSION",
    "--image-tag-mutability-exclusion-filters", "filterType=WILDCARD,filter=latest",
)
SCAN_SETTINGS = ("--image-scanning-configuration", "scanOnPush=true")


class RepositoryNotFound(RuntimeError):
    pass


def aws(action, *args):
    result = subprocess.run(
        ["aws", "ecr", action, *args, "--region", os.environ["AWS_REGION"], "--output", "json"],
        capture_output=True, text=True,
    )
    if result.returncode:
        error = re.search(r"An error occurred \(([\w.-]+)\) when calling", result.stderr)
        code = error.group(1) if error else f"CLI exit {result.returncode}"
        if action == "describe-repositories" and code == "RepositoryNotFoundException":
            raise RepositoryNotFound(code)
        raise RuntimeError(f"ECR {action} failed: {code}")
    return json.loads(result.stdout or "{}")


def describe(*names):
    rows = aws("describe-repositories", "--repository-names", *names)["repositories"]
    if sorted(row["repositoryName"] for row in rows) != sorted(names):
        raise RuntimeError("ECR returned a different set of repositories than requested")
    return {row["repositoryName"]: row for row in rows}


def required_updates(repository):
    exclusions = repository.get("imageTagMutabilityExclusionFilters")
    if (
        repository.get("imageTagMutability") != "IMMUTABLE_WITH_EXCLUSION"
        or exclusions != [{"filterType": "WILDCARD", "filter": "latest"}]
    ):
        yield "put-image-tag-mutability", TAG_SETTINGS
    if repository.get("imageScanningConfiguration", {}).get("scanOnPush") is not True:
        yield "put-image-scanning-configuration", SCAN_SETTINGS


def converge():
    try:
        current = describe(*REPOSITORIES)
    except RepositoryNotFound:
        # A named batch lookup fails as a whole if any repository is absent.
        current = {}
        for name in REPOSITORIES:
            try:
                current.update(describe(name))
            except RepositoryNotFound:
                continue

    changed = False
    for name in REPOSITORIES:
        if name not in current:
            aws("create-repository", "--repository-name", name, *TAG_SETTINGS, *SCAN_SETTINGS)
            changed = True
            continue
        for action, settings in required_updates(current[name]):
            aws(action, "--repository-name", name, *settings)
            changed = True

    if changed:
        for name, row in describe(*REPOSITORIES).items():
            if any(required_updates(row)):
                raise RuntimeError(f"ECR repository policy still differs after repair: {name}")
    print("Verified all six ECR repositories: immutable tags, latest-only exclusion, scan on push")


if __name__ == "__main__":
    converge()
