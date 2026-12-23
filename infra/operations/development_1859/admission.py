"""Read the separate, scope-bound operator decision from the public GitHub control plane."""

from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.request import Request, urlopen


REPO = "guswls3028-art/academy-backend"
WORKFLOW = ".github/workflows/review-development-1859-recovery.yml"
ENVIRONMENT_ID = 19074957889


class RecoveryError(RuntimeError):
    """A reviewed precondition failed. Keep error messages free of row contents."""


def require(condition, reason):
    if not condition:
        raise RecoveryError(reason)


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def validate_request(stage, plan, document, review):
    require(stage in ("Plan", "Apply", "Inspect"), "unexpected_stage")
    require(re.fullmatch("[0-9a-f]{64}", document), "wrong_document_hash")
    require(plan == "none" if stage == "Plan" else re.fullmatch("[0-9a-f]{64}", plan), "wrong_plan_parameter")
    require(re.fullmatch("[1-9][0-9]{0,19}", review) if stage == "Apply" else review == "none",
            "wrong_review_parameter")


def validate_result(result, stage, plan):
    require(isinstance(result, dict) and result.get("stage") == stage, "wrong_result_stage")
    require(re.fullmatch("[0-9a-f]{64}", result.get("plan", "")), "missing_result_plan")
    require(stage == "Plan" or result["plan"] == plan, "wrong_result_plan")
    require(result.get("retained") == 25, "wrong_retention_count")
    if stage == "Plan":
        require(result.get("run") == 51312132544 and result.get("targets") == [1859, 1860]
                and result.get("delete_rows") == 878 and result.get("users") == 48
                and result.get("jobs") == 45 and result.get("mock_delivery") == 34
                and isinstance(result.get("remaining_files"), int) and 0 <= result["remaining_files"] <= 86,
                "unexpected_review_scope")
    else:
        require(result.get("deleted") == 878 and result.get("files") == 0, "unexpected_cleanup_result")
        if stage == "Inspect":
            checks = ("tenants", "users", "tokens", "jobs", "results", "cache", "processes", "listeners", "common_visible")
            require(all(result.get(field) == 0 for field in checks) and result.get("review", 0) > 0, "inspection_incomplete")
    return result


def github(path):
    url = f"https://api.github.com/repos/{REPO}/{path}"
    req = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "academy-recovery-1859"})
    with urlopen(req, timeout=10) as response:
        require(response.geturl() == url, "unexpected_review_endpoint")
        data = response.read(2_000_001)
    require(len(data) <= 2_000_000, "oversized_review_response")
    return json.loads(data)


def verify_approval(run_id, source, plan_id, document_id, *, read=github, now=None):
    require(re.fullmatch(r"[1-9][0-9]{0,19}", str(run_id)), "invalid_review_id")
    require(re.fullmatch("[0-9a-f]{40}", source), "invalid_controller_source")
    require(all(re.fullmatch("[0-9a-f]{64}", s) for s in (plan_id, document_id)), "invalid_review_fingerprint")
    current = now or datetime.now(timezone.utc)
    prefix = f"actions/runs/{run_id}"
    run = read(prefix)
    require(
        (
            run["id"],
            run["event"],
            run["head_branch"],
            run["head_sha"],
            run["path"],
            run["run_attempt"],
            run["status"],
            run["conclusion"],
            run["head_repository"]["full_name"],
        )
        == (int(run_id), "workflow_dispatch", "main", source, WORKFLOW, 1, "completed", "success", REPO),
        "wrong_review_run",
    )
    require(read("git/ref/heads/main")["object"]["sha"] == source, "controller_main_changed")
    # A delayed, re-run or administratively skipped decision is not a current authorization.
    age = (current - datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))).total_seconds()
    require(0 <= age <= 3600, "review_expired")
    jobs = read(prefix + "/attempts/1/jobs?per_page=100")
    names = {"Check the two exact review fingerprints", f"Authorize 1859 {plan_id} {document_id}"}
    require(
        jobs["total_count"] == len(jobs["jobs"]) == 2
        and {job["name"] for job in jobs["jobs"]} == names
        and all(job["conclusion"] == "success" for job in jobs["jobs"]),
        "approval_plan_mismatch",
    )
    decisions = read(prefix + "/approvals")
    require(
        len(decisions) == 1
        and decisions[0]["state"] == "approved"
        and [(env["id"], env["name"]) for env in decisions[0]["environments"]] == [(ENVIRONMENT_ID, "production")],
        "missing_protected_approval",
    )
    environment = read("environments/production")
    rules = [rule for rule in environment["protection_rules"] if rule["type"] == "required_reviewers"]
    require(environment["id"] == ENVIRONMENT_ID and len(rules) == 1, "reviewer_rule_missing")
    users = {r["reviewer"]["id"] for r in rules[0]["reviewers"] if r["type"] == "User"}
    require(decisions[0]["user"]["id"] in users, "not_configured_reviewer")
    return int(run_id)
