"""Admission checks shared by the operator client and the fixed 1662 document."""

from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.request import Request, urlopen


REPO = "guswls3028-art/academy-backend"
WORKFLOW = ".github/workflows/review-development-1662-recovery.yml"
PLAN = "00bd0f4ceda00a6497a3bf7ee95e0f34da92c8c16bcaf357f1ece71333704097"
HOST = "i-0e4c1c879b9d39ecf"
ENVIRONMENT = 19074957889
LOCK = "operator-development-1662-48111009694-1"


class RecoveryError(RuntimeError):
    """Messages must be fixed reason codes without application data."""


def require(condition, reason):
    if not condition:
        raise RecoveryError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def github(path):
    url = f"https://api.github.com/repos/{REPO}/{path}"
    with urlopen(Request(url, headers={"User-Agent": "academy-1662-review"}), timeout=10) as response:
        require(response.geturl() == url, "unexpected_review_endpoint")
        data = response.read(2_000_001)
    require(len(data) <= 2_000_000, "oversized_review_response")
    return json.loads(data)


def authorize(run_id, source, document, *, read=github, now=None):
    require(re.fullmatch("[1-9][0-9]{0,19}", str(run_id)), "invalid_review")
    require(re.fullmatch("[0-9a-f]{40}", source) and re.fullmatch("[0-9a-f]{64}", document), "invalid_binding")
    prefix = f"actions/runs/{run_id}"
    run = read(prefix)
    expected = {
        "id": int(run_id), "event": "workflow_dispatch", "head_branch": "main", "head_sha": source,
        "path": WORKFLOW, "run_attempt": 1, "status": "completed", "conclusion": "success",
    }
    require(all(run.get(k) == v for k, v in expected.items())
            and run["head_repository"]["full_name"] == REPO, "wrong_review_run")
    require(read("git/ref/heads/main")["object"]["sha"] == source, "controller_main_changed")
    age = (now or datetime.now(timezone.utc)) - datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
    require(0 <= age.total_seconds() <= 3600, "review_expired")
    jobs = read(prefix + "/attempts/1/jobs?per_page=100")
    names = {
        "Validate recovery review for frontend run 48111009694 attempt 1",
        f"Review 1662 plan {PLAN} and document {document}",
    }
    require(jobs["total_count"] == len(jobs["jobs"]) == 2
            and {job["name"] for job in jobs["jobs"]} == names
            and all(job["conclusion"] == "success" for job in jobs["jobs"]), "wrong_review_fingerprints")
    env = read("environments/production")
    rules = [rule for rule in env["protection_rules"] if rule["type"] == "required_reviewers"]
    require(env["id"] == ENVIRONMENT and len(rules) == 1, "missing_reviewer_rule")
    reviewers = {r["reviewer"]["id"] for r in rules[0]["reviewers"] if r["type"] == "User"}
    decisions = read(prefix + "/approvals")
    require(len(decisions) == 1 and decisions[0]["state"] == "approved"
            and decisions[0]["user"]["id"] in reviewers
            and [(e["id"], e["name"]) for e in decisions[0]["environments"]] == [(ENVIRONMENT, "production")],
            "missing_protected_approval")
