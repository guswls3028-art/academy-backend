"""Execute the release workflow's actual classification block without AWS writes."""

from __future__ import annotations

import os
import json
import importlib.util
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/v1-build-and-push-latest.yml"


def classify(tmp_path: Path, *, base: str = "", runtime: str = "", runtime_diffs=None) -> dict[str, str]:
    source = WORKFLOW.read_text(encoding="utf-8")
    block = source.split("          changed_matches()", maxsplit=1)[1]
    block = "          changed_matches()" + block
    block = block.split("\n  # ===", maxsplit=1)[0]
    # The next job is outside the 10-space run block. Do not execute later jobs.
    lines = []
    for line in block.splitlines():
        if line.strip() and not line.startswith("          "):
            break
        lines.append(line)
    script = textwrap.dedent("\n".join(lines))
    output = tmp_path / "outputs"
    env = dict(os.environ, GITHUB_OUTPUT=output.as_posix())
    env["CHANGED_BASE"] = base
    for name in ("RELEASE", "API", "VIDEO", "MSG", "AI", "TOOLS"):
        env[f"CHANGED_{name}"] = (runtime_diffs or {}).get(name, runtime)
    # This is the actual union above changed_matches, including the base-diff
    # distinction under test, not a Python copy of the classification policy.
    union = source.split("          CHANGED=$(printf", maxsplit=1)[1].split("          # Avoid echo|grep", maxsplit=1)[
        0
    ]
    full_build = source.split("          force_full_build() {", maxsplit=1)[1].split("          if ! jq", maxsplit=1)[0]
    script = (
        textwrap.dedent("          force_full_build() {" + full_build)
        + textwrap.dedent("          CHANGED=$(printf" + union)
        + script
    )
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail"],
        input=script,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize(
    "changed",
    [
        "academy/application/use_cases/student_video_access_context.py",
        "libs/queue/client.py",
        "apps/core/models.py",
        "apps/shared/example.py",
        "apps/support/video/example.py",
        "apps/infrastructure/storage/r2.py",
        "apps/api/common/example.py",
        "apps/api/config/settings/worker.py",
        "apps/domains/students/models/profile.py",
        "manage.py",
        "docs/ssot/params.yaml",
    ],
)
def test_common_code_rebuilds_all_runtimes_without_recompiling_base(tmp_path, changed):
    outputs = classify(tmp_path, base=changed, runtime=changed)
    assert outputs == {
        "wrong_note_smoke": "true" if changed == "apps/infrastructure/storage/r2.py" else "false",
        "weekly_guide_smoke": "false",
        "build_all": "false",
        "build_base": "false",
        "build_api": "true",
        "build_video": "true",
        "build_messaging": "true",
        "build_ai": "true",
        "build_tools": "true",
    }


@pytest.mark.parametrize(
    "changed",
    [
        ".dockerignore",
        "docker/Dockerfile.base",
        "docker/native-security/build-fixed-libs.sh",
        "requirements/common.txt",
        "requirements/constraints.txt",
    ],
)
def test_changed_base_input_rebuilds_every_consumer(tmp_path, changed):
    outputs = classify(tmp_path, base=changed, runtime=changed)
    assert set(outputs.values()) == {"true"}
    assert len(outputs) == 9


def test_previous_base_source_does_not_reintroduce_already_shipped_app_changes(tmp_path):
    outputs = classify(tmp_path, base="academy/domain/old_shipped.py")
    assert set(outputs.values()) == {"false"}
    assert len(outputs) == 9


@pytest.mark.parametrize("tools_only", [False, True])
@pytest.mark.parametrize("path", [
    "apps/domains/attendance/utils/excel.py",
    "apps/domains/landing_public/services/resource_reader.py",
    "apps/domains/results/services/wrong_note_batch_service.py",
    "apps/domains/results/services/wrong_note_batch_archive.py",
    "apps/domains/results/services/wrong_note_forms.py",
    "apps/domains/results/services/wrong_note_native_form.py",
    "apps/domains/results/services/wrong_note_hwpx_merge.py",
    "apps/domains/results/services/wrong_note_document_options.py",
    "apps/domains/results/services/range_wrong_note_service.py",
])
def test_domain_formatter_change_rebuilds_its_tools_consumer(tmp_path, tools_only, path):
    outputs = classify(
        tmp_path,
        runtime="" if tools_only else path,
        runtime_diffs={"TOOLS": path} if tools_only else None,
    )
    assert outputs["build_tools"] == "true"
    assert outputs["build_api"] == ("false" if tools_only else "true")
    assert outputs["build_ai"] == ("false" if tools_only else "true")
    for unrelated in ("all", "base", "video", "messaging"):
        assert outputs[f"build_{unrelated}"] == "false"


@pytest.mark.parametrize("changed", [
    "apps/domains/results/tests/test_score_draft_edit_lease.py",
    "apps/domains/clinic/tests.py",
    "apps/support/clinic/tests/test_clinic_reminder_service.py",
    "apps/worker/video_worker/tests/test_handler.py",
    "apps/domains/messaging/tests/test_delivery.py",
    "apps/worker/tools_worker/tests/test_jobs.py",
    "academy/application/tests/test_use_case.py",
    "tests/fixtures/security-20260919/ecr-high-risk-baseline.json",
    "scripts/v1/test-workflow-governance-contract.ps1",
    "scripts/v1/test-production-source-freshness.ps1",
    "scripts/v1/test_frontend_development_qa.py",
    "scripts/v1/run-cost-waste-audit.ps1",
    "scripts/v1/README.md",
])
def test_test_only_accumulated_diffs_do_not_rebuild_any_runtime(tmp_path, changed):
    outputs = classify(tmp_path, runtime=changed)
    assert len(outputs) == 9
    assert set(outputs.values()) == {"false"}


def test_test_filter_preserves_mixed_product_change(tmp_path):
    outputs = classify(tmp_path, runtime=(
        "apps/support/clinic/tests/test_clinic_reminder_service.py\n"
        "apps/domains/results/views/score_draft_view.py"
    ))
    assert outputs["build_base"] == "false"
    assert outputs["build_api"] == "true"
    assert outputs["build_ai"] == "true"


def test_read_only_cost_audit_filter_preserves_runtime_changes(tmp_path):
    outputs = classify(tmp_path, runtime=(
        "scripts/v1/run-cost-waste-audit.ps1\n"
        "scripts/v1/run-resource-cleanup.ps1"
    ))
    assert outputs["build_api"] == "true"
    assert outputs["build_ai"] == "true"


@pytest.mark.parametrize("changed", [
    "scripts/v1/frontend_development_qa.py",
    "scripts/v1/deploy.ps1",
    "scripts/v1/test-named-runtime.py",
    "scripts/v1/nested/test-runtime.ps1",
])
def test_contract_test_filter_preserves_operational_scripts(tmp_path, changed):
    outputs = classify(tmp_path, runtime=(
        "scripts/v1/test-workflow-governance-contract.ps1\n" + changed
    ))
    assert outputs["build_api"] == "true"
    assert outputs["build_ai"] == "true"


def test_actual_release_collectors_preserve_both_sides_of_runtime_rename(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=repo, text=True, encoding="utf-8", stderr=subprocess.STDOUT
        ).strip()

    git("init", "-q")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Release fixture")
    (repo / "apps").mkdir()
    (repo / "docs").mkdir()
    (repo / "apps/runtime.py").write_text("runtime = True\n", encoding="utf-8")
    git("add", "--", "apps/runtime.py")
    git("commit", "-qm", "baseline")
    baseline = git("rev-parse", "HEAD")
    git("mv", "apps/runtime.py", "docs/runtime.md")
    git("commit", "-qm", "move runtime into docs")
    # Git's default rename detection loses the removed runtime path.
    assert git("diff", "--name-only", baseline, "HEAD") == "docs/runtime.md"

    collectors = [line.strip() for line in WORKFLOW.read_text(encoding="utf-8").splitlines()
                  if line.strip().startswith("CHANGED_") and "$(git diff " in line]
    names = ("RELEASE", "BASE", "API", "VIDEO", "MSG", "AI", "TOOLS")
    assert len(collectors) == len(names)
    env = dict(os.environ, **{f"{name}_PREV": baseline for name in names})
    script = "\n".join(collectors) + "\n" + "\n".join(
        f'printf "%s\\n" "$CHANGED_{name}"' for name in names
    )
    paths = subprocess.check_output(
        ["bash", "-e", "-o", "pipefail"], input=script, cwd=repo, env=env,
        text=True, encoding="utf-8",
    ).splitlines()
    assert paths.count("apps/runtime.py") == len(names)
    assert paths.count("docs/runtime.md") == len(names)


def test_api_patch_after_all_runtimes_shipped_shared_change_does_not_rebuild_workers(tmp_path):
    outputs = classify(
        tmp_path, base="academy/domain/old_shipped.py\ndocker/api/Dockerfile", runtime="docker/api/Dockerfile"
    )
    assert [key for key, value in outputs.items() if value == "true"] == ["build_api"]


def test_lagged_messaging_shared_change_is_not_hidden_by_newer_release(tmp_path):
    outputs = classify(tmp_path, runtime_diffs={"MSG": "academy/domain/unshipped.py"})
    assert outputs["build_base"] == "false"
    assert all(outputs[f"build_{name}"] == "true" for name in ("api", "video", "messaging", "ai", "tools"))


@pytest.mark.parametrize(
    "changed",
    [
        ".dockerignore",
        "docker/Dockerfile.base",
        "docker/native-security/build-fixed-libs.sh",
        "requirements/constraints.txt",
        "requirements/common.txt",
    ],
)
def test_already_promoted_base_still_catches_up_a_lagged_runtime(tmp_path, changed):
    outputs = classify(tmp_path, runtime_diffs={"MSG": changed})
    assert outputs["build_base"] == "false"
    assert all(outputs[f"build_{name}"] == "true" for name in ("api", "video", "messaging", "ai", "tools"))


def test_unshipped_base_change_still_rebuilds_all_when_runtime_diff_is_empty(tmp_path):
    outputs = classify(tmp_path, base="docker/native-security/build-fixed-libs.sh")
    assert set(outputs.values()) == {"true"}


@pytest.mark.parametrize("release_path,tools_path,expected", [
    ("apps/domains/results/services/range_wrong_note_service.py", "", "true"),
    ("apps/core/services/development_qa_queue_ack.py", "", "true"),
    ("apps/domains/ai/callbacks.py", "", "true"),
    ("apps/domains/ai/gateway.py", "", "true"),
    ("apps/support/ai/callback_dependencies.py", "", "true"),
    ("apps/domains/results/models/wrong_note_pdf.py", "", "true"),
    ("apps/domains/results/models/wrong_note_template.py", "", "true"),
    ("apps/domains/results/serializers/wrong_note_pdf_serializers.py", "", "true"),
    ("academy/domain/tools/question_splitter.py", "", "true"),
    ("apps/domains/results/services/wrong_note_batch_service.py", "", "true"),
    ("academy/application/use_cases/ai/pipelines/paired_source_pipeline.py", "", "true"),
    ("academy/framework/workers/ai_sqs_worker.py", "", "true"),
    ("apps/core/services/wrong_note_development_scenario.py", "", "true"),
    ("apps/core/services/excel_roster_development_scenario.py", "", "true"),
    ("apps/domains/students/views/course_import.py", "", "true"),
    ("apps/support/students/course_plan.py", "", "true"),
    ("apps/support/students/course_upload.py", "", "true"),
    ("apps/support/students/course_worker.py", "", "true"),
    ("apps/support/enrollment/registration_notices.py", "", "true"),
    ("apps/core/services/problem_conversion_development_scenario.py", "", "true"),
    ("academy/application/use_cases/ai/pipelines/numbered_pdf_pipeline.py", "", "true"),
    ("academy/adapters/tools/hwp_endnote_images.py", "", "true"),
    ("apps/domains/exams/views/question_images.py", "", "true"),
    ("apps/infrastructure/storage/exam_images.py", "", "true"),
    ("apps/infrastructure/storage/image_uploads.py", "", "true"),
    ("apps/domains/tools/problem_review/worker.py", "", "true"),
    ("apps/domains/tools/problem_studio/conversion_worker.py", "", "true"),
    ("apps/domains/tools/problem_studio/conversion_ai.py", "", "true"),
    ("academy/application/services/excel_parsing_service.py", "", "true"),
    ("academy/application/use_cases/ai/pipelines/excel_handler.py", "", "true"),
    ("apps/domains/enrollment/views.py", "", "true"),
    ("apps/domains/enrollment/services/__init__.py", "", "true"),
    ("apps/domains/students/views/student_views.py", "", "true"),
    ("apps/domains/students/services/import_students.py", "", "true"),
    ("apps/domains/attendance/views/calendar.py", "", "false"),
    ("", "apps/domains/results/services/range_wrong_note_service.py", "false"),
])
def test_wrong_note_verification_uses_the_last_successful_release(tmp_path, release_path, tools_path, expected):
    outputs = classify(tmp_path, runtime_diffs={"RELEASE": release_path, "TOOLS": tools_path})
    assert outputs["wrong_note_smoke"] == expected


@pytest.mark.parametrize("release_path,worker_path,expected", [
    ("apps/domains/results/services/weekly_guide.py", "", "true"),
    ("apps/support/messaging/weekly_guide_delivery.py", "", "true"),
    ("apps/support/attendance/class_alerts.py", "", "true"),
    ("apps/worker/messaging_worker/sqs_main.py", "", "true"),
    ("apps/domains/messaging/alimtalk_content_builders.py", "", "true"),
    ("academy/adapters/db/django/repositories_messaging.py", "", "true"),
    ("apps/domains/messaging/management/commands/process_scheduled_notifications.py", "", "true"),
    ("apps/core/services/weekly_guide_development_scenario.py", "", "true"),
    ("apps/domains/attendance/views/calendar.py", "", "false"),
    ("", "apps/support/messaging/weekly_guide_delivery.py", "false"),
])
def test_weekly_guide_verification_uses_the_last_successful_release(tmp_path, release_path, worker_path, expected):
    outputs = classify(tmp_path, runtime_diffs={"RELEASE": release_path, "MSG": worker_path})
    assert outputs["weekly_guide_smoke"] == expected


def test_api_only_input_keeps_selective_builds(tmp_path):
    outputs = classify(tmp_path, runtime="docker/api/Dockerfile")
    assert outputs["build_api"] == "true"
    assert [key for key, value in outputs.items() if value == "true"] == ["build_api"]


SPEC = importlib.util.spec_from_file_location("resolve_release_base", ROOT / "scripts/v1/resolve_release_base.py")
assert SPEC and SPEC.loader
resolver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resolver)
DIGEST = "sha256:" + "a" * 64
TAG = "sha-" + "b" * 40 + "-run-123-1"


def baseline():
    return {
        "schemaVersion": 1,
        "complete": True,
        "status": "successful",
        "images": {"academy-base": {"digest": DIGEST, "tag": TAG}},
    }


def response(*, digest=DIGEST, tags=None):
    return {
        "imageDetails": [
            {"repositoryName": "academy-base", "imageDigest": digest, "imageTags": [TAG] if tags is None else tags}
        ]
    }


def fake_ecr(monkeypatch, *, result=None, error=""):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 60
        return SimpleNamespace(
            returncode=1 if error else 0, stderr=error, stdout=json.dumps(response() if result is None else result)
        )

    monkeypatch.setattr(resolver.subprocess, "run", run)
    return calls


def test_reuse_uses_successful_immutable_digest_and_tag_not_latest(monkeypatch):
    calls = fake_ecr(monkeypatch)
    assert resolver.requires_rebuild(baseline(), "ap-northeast-2") is False
    assert calls == [
        [
            "aws",
            "ecr",
            "describe-images",
            "--repository-name",
            "academy-base",
            "--image-ids",
            f"imageDigest={DIGEST}",
            "--region",
            "ap-northeast-2",
            "--output",
            "json",
        ]
    ]


@pytest.mark.parametrize("code", ["ImageNotFoundException", "RepositoryNotFoundException"])
def test_confirmed_missing_base_selects_official_full_rebuild(monkeypatch, code):
    fake_ecr(monkeypatch, error=f"An error occurred ({code}) when calling DescribeImages")
    assert resolver.requires_rebuild(baseline(), "ap-northeast-2") is True


@pytest.mark.parametrize(
    "error",
    [
        "An error occurred (AccessDeniedException)",
        "Unable to locate credentials",
        "Could not connect to the endpoint URL",
        "Unknown error mentioning ImageNotFoundException",
    ],
)
def test_unknown_or_authorization_failures_do_not_become_rebuild_success(monkeypatch, error):
    fake_ecr(monkeypatch, error=error)
    with pytest.raises(resolver.BaseIdentityError, match="identity is unverified"):
        resolver.requires_rebuild(baseline(), "ap-northeast-2")


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"imageDetails": []},
        {"imageDetails": [None]},
        {"imageDetails": [{}, {}]},
        response(digest="sha256:" + "c" * 64),
        response(tags=["latest"]),
    ],
)
def test_ambiguous_or_drifted_identity_is_blocked(monkeypatch, result):
    fake_ecr(monkeypatch, result=result)
    with pytest.raises(resolver.BaseIdentityError):
        resolver.requires_rebuild(baseline(), "ap-northeast-2")


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "candidate"},
        {"complete": False},
        {"schemaVersion": 2},
        {"images": {}},
        {"images": []},
        {"images": {"academy-base": {"digest": "latest", "tag": TAG}}},
    ],
)
def test_invalid_baseline_is_not_an_ecr_reuse_candidate(monkeypatch, patch):
    calls = fake_ecr(monkeypatch)
    with pytest.raises(resolver.BaseIdentityError):
        resolver.requires_rebuild({**baseline(), **patch}, "ap-northeast-2")
    assert not calls


def test_confirmed_missing_base_propagates_to_all_existing_build_and_deploy_flags():
    source = WORKFLOW.read_text(encoding="utf-8")
    outputs = source.split("    outputs:", maxsplit=1)[1].split("    steps:", maxsplit=1)[0]
    for name in ("base", "api", "video", "messaging", "ai", "tools"):
        assert (
            f"build_{name}: ${{{{ steps.base-reuse.outputs.rebuild == 'true' || "
            f"steps.changes.outputs.build_{name} == 'true' }}}}"
        ) in outputs
    assert (
        "force_full: ${{ steps.base-reuse.outputs.rebuild == 'true' || steps.changes.outputs.build_all == 'true' }}"
    ) in outputs


@pytest.mark.parametrize(
    "error, expected",
    [
        ("", "rebuild=false\n"),
        ("An error occurred (ImageNotFoundException)", "rebuild=true\n"),
        ("An error occurred (AccessDeniedException)", None),
    ],
)
def test_cli_emits_a_decision_only_after_exact_identity_read(tmp_path, monkeypatch, error, expected):
    prior = tmp_path / "baseline.json"
    prior.write_text(json.dumps(baseline()), encoding="utf-8")
    output = tmp_path / "github-output"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "resolve_release_base.py",
            "--baseline",
            str(prior),
            "--region",
            "ap-northeast-2",
            "--github-output",
            str(output),
        ],
    )
    fake_ecr(monkeypatch, error=error)
    assert resolver.main() == (1 if expected is None else 0)
    if expected is None:
        assert not output.exists()
    else:
        assert output.read_text(encoding="utf-8") == expected


def test_ecr_timeout_is_not_a_confirmed_missing_image(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("aws", 60)

    monkeypatch.setattr(resolver.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        resolver.requires_rebuild(baseline(), "ap-northeast-2")
