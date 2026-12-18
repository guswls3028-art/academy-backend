from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def load_snapshot_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "lint" / "refactor_boundary_snapshot.py"
    spec = importlib.util.spec_from_file_location("refactor_boundary_snapshot_for_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def configure_snapshot_roots(snapshot, tmp_path, monkeypatch):
    backend = tmp_path / "backend"
    apps_domains = backend / "apps" / "domains"
    academy_domain = backend / "academy" / "domain"
    academy_adapters = backend / "academy" / "adapters"
    apps_domains.mkdir(parents=True)
    academy_domain.mkdir(parents=True)
    academy_adapters.mkdir(parents=True)

    monkeypatch.setattr(snapshot, "BACKEND_DIR", backend)
    monkeypatch.setattr(snapshot, "APPS_DOMAINS_DIR", apps_domains)
    monkeypatch.setattr(snapshot, "ACADEMY_DOMAIN_DIR", academy_domain)
    monkeypatch.setattr(snapshot, "ACADEMY_ADAPTERS_DIR", academy_adapters)
    monkeypatch.setattr(snapshot, "SCAN_ROOTS", (apps_domains, academy_domain, academy_adapters))
    return backend, apps_domains


def test_strict_touched_filters_findings_to_changed_files(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    changed = apps_domains / "clinic" / "views.py"
    unchanged = apps_domains / "attendance" / "views.py"
    changed.parent.mkdir()
    unchanged.parent.mkdir()
    changed.write_text("from apps.domains.students.models import Student\n", encoding="utf-8")
    unchanged.write_text("from apps.domains.lectures.models import Lecture\n", encoding="utf-8")

    findings = snapshot.scan_file(changed) + snapshot.scan_file(unchanged)
    strict_findings = snapshot.findings_for_paths(findings, {"apps/domains/clinic/views.py"})

    assert len(strict_findings) == 1
    assert strict_findings[0].path == "apps/domains/clinic/views.py"
    assert strict_findings[0].kind == "cross_domain_internal_import"


def test_strict_touched_allows_public_cross_domain_selector_import(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    changed = apps_domains / "results" / "service.py"
    changed.parent.mkdir()
    changed.write_text("from apps.domains.submissions.selectors import read_answers\n", encoding="utf-8")

    findings = snapshot.scan_file(changed)
    strict_findings = snapshot.strict_findings_for_paths(findings, {"apps/domains/results/service.py"})

    assert snapshot.summarize(findings) == {"cross_domain_import": 1}
    assert strict_findings == []


def test_public_cross_domain_contract_import_is_not_a_finding(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    changed = apps_domains / "exams" / "service.py"
    changed.parent.mkdir()
    changed.write_text("from apps.domains.ai.contracts import dispatch_job\n", encoding="utf-8")

    assert snapshot.scan_file(changed) == []


def test_cross_domain_internal_import_remains_a_finding(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    changed = apps_domains / "exams" / "service.py"
    changed.parent.mkdir()
    changed.write_text("from apps.domains.ai.services.queue import dispatch_job\n", encoding="utf-8")

    findings = snapshot.scan_file(changed)

    assert snapshot.summarize(findings) == {"cross_domain_internal_import": 1}


def test_split_runtime_test_findings(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    runtime_file = apps_domains / "results" / "views.py"
    test_file = apps_domains / "results" / "tests" / "test_views.py"
    runtime_file.parent.mkdir()
    test_file.parent.mkdir(parents=True)
    runtime_file.write_text("from apps.domains.exams.models import Exam\n", encoding="utf-8")
    test_file.write_text("from apps.domains.exams.models import Exam\n", encoding="utf-8")

    findings = snapshot.scan_file(runtime_file) + snapshot.scan_file(test_file)
    runtime_findings, test_findings = snapshot.split_runtime_test_findings(findings)

    assert len(runtime_findings) == 1
    assert len(test_findings) == 1
    assert runtime_findings[0].path == "apps/domains/results/views.py"
    assert test_findings[0].path == "apps/domains/results/tests/test_views.py"


def test_strict_touched_grandfathers_unchanged_boundary_identity():
    snapshot = load_snapshot_module()
    existing = snapshot.Finding(
        "cross_domain_internal_import",
        "apps/domains/clinic/tests.py",
        20,
        "apps.domains.enrollment.models",
    )
    shifted_same_identity = snapshot.Finding(
        "cross_domain_internal_import",
        "apps/domains/clinic/tests.py",
        24,
        "apps.domains.enrollment.models",
    )
    newly_introduced = snapshot.Finding(
        "cross_domain_internal_import",
        "apps/domains/clinic/tests.py",
        25,
        "apps.domains.students.models",
    )

    result = snapshot.exclude_base_findings(
        [shifted_same_identity, newly_introduced],
        [existing],
    )

    assert result == [newly_introduced]


def test_collect_touched_files_keeps_only_scanned_python_paths(tmp_path, monkeypatch):
    snapshot = load_snapshot_module()
    _, apps_domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)

    scanned = apps_domains / "clinic" / "views.py"
    migration = apps_domains / "clinic" / "migrations" / "0001_initial.py"
    docs = tmp_path / "backend" / "docs" / "note.md"
    scanned.parent.mkdir()
    migration.parent.mkdir()
    docs.parent.mkdir()
    scanned.write_text("", encoding="utf-8")
    migration.write_text("", encoding="utf-8")
    docs.write_text("", encoding="utf-8")

    touched = snapshot.collect_touched_files(
        base_ref=None,
        explicit_files=[
            "apps/domains/clinic/views.py",
            "apps/domains/clinic/migrations/0001_initial.py",
            "docs/note.md",
        ],
        include_working_tree=False,
    )

    assert touched == {"apps/domains/clinic/views.py"}


def init_boundary_repo(backend, monkeypatch):
    # A caller such as a hook can export its own index and worktree.
    for name in subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).splitlines():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "commit.gpgSign=false", *args],
            cwd=backend,
            text=True,
        ).strip()

    git("init", "-q", "-b", "base")
    git("config", "user.name", "Boundary tests")
    git("config", "user.email", "tests@example.invalid")
    git("config", "core.quotePath", "true")
    git("config", "diff.renames", "true")
    return git


def run_strict(snapshot, monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["snapshot", "--strict-touched", "--json", *args])
    status = snapshot.main()
    return status, json.loads(capsys.readouterr().out)


def test_move_between_domains_is_checked_in_index_and_commit(tmp_path, monkeypatch, capsys):
    snapshot = load_snapshot_module()
    backend, domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)
    git = init_boundary_repo(backend, monkeypatch)
    source = domains / "students" / "helpers.py"
    target = domains / "clinic" / "helpers.py"
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_text("from apps.domains.students.models import Student\n", encoding="utf-8")
    git("add", "apps")
    git("commit", "-qm", "Same-domain import")
    git("mv", snapshot.rel(source), snapshot.rel(target))

    for args in [(), ("--base-ref", "HEAD^")]:
        if args:
            git("commit", "-qm", "Move to a different domain")
        status, payload = run_strict(snapshot, monkeypatch, capsys, *args)
        assert status == 1
        assert payload["touched_files"] == ["apps/domains/clinic/helpers.py"]
        assert payload["strict_summary"] == {"cross_domain_internal_import": 1}


def test_symlink_is_checked_in_its_own_domain(tmp_path, monkeypatch, capsys):
    snapshot = load_snapshot_module()
    backend, domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)
    git = init_boundary_repo(backend, monkeypatch)
    source = domains / "students" / "helpers.py"
    alias = domains / "clinic" / "helpers.py"
    source.parent.mkdir()
    alias.parent.mkdir()
    source.write_text("from apps.domains.students.models import Student\n", encoding="utf-8")
    git("add", "apps")
    git("commit", "-qm", "Same-domain import")
    try:
        alias.symlink_to("../students/helpers.py")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows account lacks symbolic link privilege")
        raise

    status, payload = run_strict(snapshot, monkeypatch, capsys)
    assert status == 1
    assert payload["touched_files"] == ["apps/domains/clinic/helpers.py"]
    assert payload["strict_summary"] == {"cross_domain_internal_import": 1}


def test_utf8_paths_are_checked_at_each_worktree_stage(tmp_path, monkeypatch, capsys):
    snapshot = load_snapshot_module()
    backend, domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)
    git = init_boundary_repo(backend, monkeypatch)
    git("commit", "-qm", "Start", "--allow-empty")
    module = domains / "clinic" / "학생 검색.py"
    module.parent.mkdir()
    module.write_text("import redis\n", encoding="utf-8")
    for stage in ("untracked", "staged", "committed", "modified"):
        args = ()
        if stage == "staged":
            git("add", "apps")
        elif stage == "committed":
            git("commit", "-qm", "Add module")
            args = ("--base-ref", "HEAD^")
        elif stage == "modified":
            module.write_text("import redis\nimport boto3\n", encoding="utf-8")
        status, payload = run_strict(snapshot, monkeypatch, capsys, *args)
        assert status == 1, stage
        assert payload["touched_files"] == ["apps/domains/clinic/학생 검색.py"]
        assert payload["strict_summary"] == {"domain_infra_import": 1}
        assert payload["strict_findings"][0]["detail"] == ("boto3" if stage == "modified" else "redis")


def test_comparison_and_changed_paths_share_the_same_merge_base(tmp_path, monkeypatch, capsys):
    snapshot = load_snapshot_module()
    backend, domains = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)
    git = init_boundary_repo(backend, monkeypatch)
    module = domains / "clinic" / "service.py"
    module.parent.mkdir()
    module.write_text("import redis\n", encoding="utf-8")
    git("add", "apps")
    git("commit", "-qm", "Common ancestor")
    git("branch", "feature")
    module.write_text("import boto3\n", encoding="utf-8")
    git("commit", "-qam", "Independent change upstream")
    base = git("rev-parse", "HEAD")
    git("checkout", "-q", "feature")
    module.write_text("# Moved down\nimport redis\nimport boto3\n", encoding="utf-8")
    git("commit", "-qam", "Introduce boto3")

    status, payload = run_strict(snapshot, monkeypatch, capsys, "--base-ref", base)
    assert status == 1
    assert [item["detail"] for item in payload["strict_findings"]] == ["boto3"]


def test_invalid_base_ref_fails_instead_of_passing_an_empty_diff(tmp_path, monkeypatch, capsys):
    snapshot = load_snapshot_module()
    backend, _ = configure_snapshot_roots(snapshot, tmp_path, monkeypatch)
    git = init_boundary_repo(backend, monkeypatch)
    git("commit", "-qm", "Start", "--allow-empty")
    monkeypatch.setattr(sys, "argv", ["snapshot", "--strict-touched", "--base-ref", "missing-ref"])

    assert snapshot.main() == 2
    assert "could not resolve touched files" in capsys.readouterr().err


def test_current_boundary_counts_do_not_exceed_baseline():
    snapshot = load_snapshot_module()
    files = [path for root in snapshot.SCAN_ROOTS for path in snapshot.iter_py_files(root)]
    findings = []
    for path in files:
        findings.extend(snapshot.scan_file(path))

    summary = snapshot.summarize(findings)
    regressions = {
        kind: (summary.get(kind, 0), baseline)
        for kind, baseline in snapshot.BASELINE_SUMMARY.items()
        if summary.get(kind, 0) > baseline
    }

    assert not regressions, (
        "Refactor boundary baseline increased. Reduce the new coupling or, if "
        "the increase is intentional, update BASELINE_SUMMARY with the audit evidence: "
        f"{regressions}"
    )
