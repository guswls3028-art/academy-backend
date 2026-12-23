"""Keep a backend rollout from retiring the host used by frontend release QA."""

import argparse
import json
import subprocess
import time


REPO = "guswls3028-art/academy-frontend"
WORKFLOW = "quality-gate.yml"
READINESS = "Wait for verified backend development baseline"
CANARY = "Same-artifact isolated development real-use"
ACTIVE = ("requested", "pending", "queued", "waiting", "in_progress")


class IncompleteListing(ValueError):
    """The count and rows can disagree while a workflow changes state."""


def github(path):
    response = subprocess.run(
        ["gh", "api", f"repos/{REPO}/actions/{path}"],
        capture_output=True, check=True, timeout=20,
    )
    return json.loads(response.stdout)


def rows(payload, key):
    count, items = payload["total_count"], payload[key]
    if type(count) is not int or not isinstance(items, list) or count != len(items) or count > 100:
        raise IncompleteListing("Incomplete GitHub Actions listing")
    return items


def frontend_owners(read=github):
    # A newer queued run must not hide an older attempt still doing cleanup.
    owners = set()
    for status in ACTIVE:
        listing = read(f"workflows/{WORKFLOW}/runs?branch=main&status={status}&per_page=100")
        for run in rows(listing, "workflow_runs"):
            if run["event"] == "pull_request":
                continue
            rid, attempt = run["id"], run["run_attempt"]
            if not (run["event"] in ("push", "workflow_dispatch") and run["head_branch"] == "main"
                    and run["head_repository"]["full_name"] == REPO and run["path"] == f".github/workflows/{WORKFLOW}"
                    and type(rid) is int and rid > 0 and type(attempt) is int and attempt > 0):
                raise ValueError("Unexpected frontend release identity")
            jobs = rows(read(f"runs/{rid}/attempts/{attempt}/jobs?per_page=100"), "jobs")
            for job in jobs:
                if (job["run_id"], job["run_attempt"], job["head_sha"]) != (rid, attempt, run["head_sha"]):
                    raise ValueError("Unbound frontend release job")
            # Readiness itself waits for us. Only reserve the host after it has
            # passed, including the handoff before the canary job is scheduled.
            canary = [job for job in jobs if job["name"] == CANARY]
            ready = any(job["name"] == READINESS and job["conclusion"] == "success" for job in jobs)
            if (ready and not canary) or any(job["status"] != "completed" for job in canary):
                owners.add((rid, attempt))
    return sorted(owners)


def wait_for_qa(timeout, observe=frontend_owners, now=time.monotonic, sleep=time.sleep):
    deadline = now() + timeout
    retries = 0
    while True:
        try:
            owners = observe()
        except (IncompleteListing, subprocess.SubprocessError, json.JSONDecodeError):
            if retries >= 2:
                raise
            retries += 1
            print("Retrying frontend release readback.", flush=True)
            sleep(retries)
            continue
        retries = 0
        if not owners:
            print("Frontend development QA slot is clear.")
            return
        print(f"Development host reserved by frontend run/attempt {owners}", flush=True)
        remaining = deadline - now()
        if remaining <= 0:
            raise SystemExit("Frontend QA still active. Retry the full release after verified cleanup.")
        sleep(min(60, remaining))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-now", action="store_true")
    args = parser.parse_args()
    # Never wait behind a frontend canary while holding the production lock.
    wait_for_qa(0 if args.check_now else 125 * 60)
