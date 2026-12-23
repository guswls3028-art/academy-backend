"""Cross-repository development host handoff, without network or AWS calls."""
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ".github/scripts/wait_frontend_qa.py"
guard = runpy.run_path(str(ROOT / SCRIPT))
owners = guard["frontend_owners"]
wait = guard["wait_for_qa"]
run = dict(id=42, run_attempt=2, head_sha="a" * 40, head_branch="main", event="push",
           head_repository={"full_name": guard["REPO"]}, path=".github/workflows/quality-gate.yml")


def job(name, status="in_progress", conclusion=None, **extra):
    return {"name": name, "run_id": 42, "run_attempt": 2, "head_sha": "a" * 40,
            "status": status, "conclusion": conclusion, **extra}


def listing(jobs, release=run):
    def read(path):
        if path.startswith("workflows/quality-gate.yml/runs?branch=main&"):
            runs = [release] if "status=in_progress&" in path else []
            return {"total_count": len(runs), "workflow_runs": runs}
        assert path == "runs/42/attempts/2/jobs?per_page=100"
        return {"total_count": len(jobs), "jobs": jobs}
    return read


def test_backend_does_not_wait_on_frontend_waiting_on_it():
    assert owners(listing([job(guard["READINESS"])])) == []
    assert owners(listing([job(guard["CANARY"])], dict(run, event="pull_request"))) == []
    assert owners(listing([job(guard["CANARY"], "completed", "success")])) == []


def test_handoff_includes_queuing_and_cleanup_even_without_previous_attempt_jobs():
    assert owners(listing([job(guard["READINESS"], "completed", "success")])) == [(42, 2)]
    for state in ("queued", "in_progress"):
        assert owners(listing([job(guard["CANARY"], state)], dict(run, event="workflow_dispatch"))) == [(42, 2)]


def test_unknown_or_incomplete_results_never_admit_a_release():
    with pytest.raises(ValueError, match="identity"):
        owners(listing([], dict(run, head_branch="preview")))
    with pytest.raises(ValueError, match="Unbound"):
        owners(listing([job(guard["CANARY"], run_attempt=1)]))
    with pytest.raises(ValueError, match="Incomplete"):
        owners(lambda _: {"total_count": 1, "workflow_runs": []})
    with pytest.raises(TimeoutError):
        wait(0, observe=Mock(side_effect=TimeoutError))


def test_wait_is_bounded_and_second_check_never_sleeps_under_lock():
    busy = [(42, 2)]
    sleep = Mock()
    wait(125 * 60, observe=Mock(side_effect=[busy, []]), now=lambda: 0, sleep=sleep)
    sleep.assert_called_once_with(60)
    with pytest.raises(SystemExit, match="still active"):
        wait(0, observe=lambda: busy, now=lambda: 0, sleep=sleep)
    sleep.assert_called_once_with(60)
    with pytest.raises(SystemExit, match="still active"):
        wait(60, observe=lambda: busy, now=Mock(side_effect=[0, 0, 60]), sleep=sleep)


def test_transient_listing_is_rechecked_and_cannot_hide_an_active_canary():
    incomplete = guard["IncompleteListing"]
    with pytest.raises(SystemExit, match="still active"):
        wait(0, observe=Mock(side_effect=[incomplete, [(42, 2)]]), sleep=Mock())
    read = Mock(side_effect=incomplete)
    with pytest.raises(incomplete):
        wait(0, observe=read, sleep=Mock())
    assert read.call_count == 3


def test_guard_precedes_credentials_and_rechecks_before_publication():
    workflow = ROOT / ".github/workflows/v1-build-and-push-latest.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    lock = jobs["acquire-production-lock"]["steps"]
    assert SCRIPT in lock[0]["with"]["sparse-checkout"].splitlines()
    assert lock[1]["run"] == f"python3 {SCRIPT}"
    assert "configure-aws-credentials" in lock[2]["uses"]
    dev = jobs["verify-api-development"]["steps"]
    publish = next(i for i, step in enumerate(dev) if step.get("id") == "development-env")
    check = dev[publish - 1]
    assert check["run"].index(f"{SCRIPT} --check-now") < check["run"].index("deployment_lock.py renew")
    for step in (lock[1], check):
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert "continue-on-error" not in step and "if" not in step
