"""Observe exact Academy release runs for tenant onboarding. Never writes to GitHub."""

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass

WORKFLOWS = {
    "backend": "v1-build-and-push-latest.yml",
    "frontend": "quality-gate.yml",
}


@dataclass(frozen=True)
class Target:
    repo: str
    run: int
    attempt: int
    sha: str

    @property
    def path(self):
        return f"repos/guswls3028-art/academy-{self.repo}/actions/runs/{self.run}"


def parse_target(repo, value):
    match = re.fullmatch(r"([1-9][0-9]*):([1-9][0-9]*):([a-f0-9]{40})", value)
    if not match:
        raise ValueError(f"{repo} requires RUN_ID:ATTEMPT:FULL_SHA")
    run, attempt, sha = match.groups()
    return Target(repo, int(run), int(attempt), sha)


def get(path):
    response = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
        timeout=20, capture_output=True, check=True,
    )
    return json.loads(response.stdout)


def inspect(target):
    run = get(target.path)
    if not (
        run["id"] == target.run and run["run_attempt"] == target.attempt
        and run["head_branch"] == "main" and run["head_sha"] == target.sha
        and run["repository"]["full_name"] == f"guswls3028-art/academy-{target.repo}"
        and run["path"] == ".github/workflows/" + WORKFLOWS[target.repo]
        and run["event"] in {"push", "workflow_dispatch"}
    ):
        raise ValueError(f"{target.repo} release identity changed")
    state = run["status"]
    if state == "waiting":
        pending = get(target.path + "/pending_deployments")
        if len(pending) != 1 or pending[0]["environment"]["name"] != "production":
            return "inspect-wait"
        return "review-production" if pending[0]["current_user_can_approve"] is True else "inspect-reviewer"
    if state == "completed":
        return "run-succeeded" if run["conclusion"] == "success" else "inspect-result"
    if state not in {"queued", "requested", "pending", "in_progress"}:
        return "inspect-result"
    return "running"


def watch(targets, seconds):
    """Return on the first actionable change. A successful run still needs live readback."""
    deadline = time.monotonic() + seconds
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as executor:
        while True:
            states = dict(zip(targets, executor.map(inspect, targets)))
            remaining = deadline - time.monotonic()
            if remaining <= 0 or set(states.values()) != {"running"}:
                for t, state in states.items():
                    print(t.repo, t.run, t.attempt, t.sha, state, flush=True)
            if any(state.startswith("inspect-") for state in states.values()):
                return 2
            if "review-production" in states.values():
                return 3
            if all(state == "run-succeeded" for state in states.values()):
                return 0
            if "run-succeeded" in states.values():
                return 4
            if remaining <= 0:
                return 1
            time.sleep(min(30, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for repo in WORKFLOWS:
        parser.add_argument("--" + repo, metavar="RUN_ID:ATTEMPT:FULL_SHA")
    parser.add_argument("--wait", type=int, default=0, help="Maximum seconds, default one snapshot")
    args = parser.parse_args()
    try:
        targets = [parse_target(repo, getattr(args, repo)) for repo in WORKFLOWS if getattr(args, repo)]
        if not targets or not 0 <= args.wait <= 10800:
            parser.error("Select one or both releases and a wait from 0 to 10800 seconds")
        return watch(targets, args.wait)
    except (KeyError, IndexError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Release readback unavailable ({type(exc).__name__}). Verify exact run.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
