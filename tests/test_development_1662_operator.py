"""No credentials or actual service actions. Exercise both sides of the protected operation."""

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest
from django.db import connection

from apps.core.models import OpsAuditLog, Tenant
from infra.operations.development_1662 import admission, controller, document, host, recovery


SOURCE = "a" * 40
DOCUMENT = "b" * 64
NOW = datetime(2026, 12, 10, 9, tzinfo=timezone.utc)
# The operator verifies every byte of the release manifest at 1cffd507.
ORIGINAL_MANIFEST = Path(__file__).parent / "fixtures" / "development_1662_manifest.json"


def decision():
    prefix = "actions/runs/37"
    return {
        prefix: {
            "id": 37, "event": "workflow_dispatch", "head_branch": "main", "head_sha": SOURCE,
            "path": admission.WORKFLOW, "run_attempt": 1, "status": "completed", "conclusion": "success",
            "head_repository": {"full_name": admission.REPO}, "updated_at": NOW.isoformat(),
        },
        "git/ref/heads/main": {"object": {"sha": SOURCE}},
        prefix + "/attempts/1/jobs?per_page=100": {"total_count": 2, "jobs": [
            {"name": "Validate recovery review for frontend run 48111009694 attempt 1", "conclusion": "success"},
            {"name": f"Review 1662 plan {admission.PLAN} and document {DOCUMENT}", "conclusion": "success"},
        ]},
        prefix + "/approvals": [{"state": "approved", "user": {"id": 9},
                                 "environments": [{"id": admission.ENVIRONMENT, "name": "production"}]}],
        "environments/production": {"id": admission.ENVIRONMENT, "protection_rules": [{
            "type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"id": 9}}],
        }]},
    }


def test_admission_is_specific_to_source_attempt_fingerprints_and_reviewer():
    data = decision()
    admission.authorize(37, SOURCE, DOCUMENT, read=data.__getitem__, now=NOW)
    for key, value in (("head_sha", "e" * 40), ("run_attempt", 2), ("path", "another"),
                       ("updated_at", "2026-12-10T07:00:00Z")):
        different = decision()
        different["actions/runs/37"][key] = value
        with pytest.raises(admission.RecoveryError):
            admission.authorize(37, SOURCE, DOCUMENT, read=different.__getitem__, now=NOW)
    with pytest.raises(admission.RecoveryError, match="fingerprints"):
        admission.authorize(37, SOURCE, "e" * 64, read=data.__getitem__, now=NOW)
    data["actions/runs/37/approvals"][0]["user"]["id"] = 10
    with pytest.raises(admission.RecoveryError, match="protected"):
        admission.authorize(37, SOURCE, DOCUMENT, read=data.__getitem__, now=NOW)


def test_document_embeds_fixed_sources_only(monkeypatch):
    monkeypatch.setattr(document, "MANIFEST", ORIGINAL_MANIFEST)
    plan = {k: {} for k in ("database", "per_model_counts", "fk_impact_by_model", "keep", "r2")}
    plan.update(account_ids_sha256="test", external_work={"job_ids_sha256": "test"})
    monkeypatch.setattr(document.review_evidence, "verify", lambda *_: {"plan_sha256": admission.PLAN})
    monkeypatch.setattr(document.review_evidence, "load_plan", lambda *_: plan)
    monkeypatch.setattr(document, "compare", lambda *_: None)
    inventory = [[f"private-object-{n}", "etag", 30] for n in range(78)]
    raw = document.render(SOURCE, b"", b"", inventory)
    assert len(raw) < 65536 and b"private-object-" not in raw
    doc = json.loads(raw)
    assert set(doc["parameters"]) == {"Stage", "DocumentDigest", "Review"}
    assert doc["parameters"]["Stage"]["allowedValues"] == ["Plan", "Apply", "Inspect"]
    script, = doc["mainSteps"][0]["inputs"]["runCommand"]
    assert "{{" not in script and admission.HOST in script and admission.PLAN in script
    compile(script.split("<<'FIXED_1662'\n")[1].rsplit("\nFIXED_1662", 1)[0], "host", "exec")


def test_original_manifest_rejects_changed_worker_digest(monkeypatch, tmp_path):
    manifest = json.loads(ORIGINAL_MANIFEST.read_bytes())
    manifest["images"]["academy-tools-worker"]["digest"] = "sha256:" + "0" * 64
    changed = tmp_path / "changed.json"
    changed.write_bytes((json.dumps(manifest, indent=2) + "\n").encode())
    monkeypatch.setattr(document, "MANIFEST", changed)
    with pytest.raises(admission.RecoveryError, match="release_manifest_changed"):
        document.original_manifest()


def test_registered_document_must_be_private_and_identical(monkeypatch):
    info = {"Owner": "809466760795", "Name": document.NAME, "Status": "Active", "DocumentType": "Command",
            "HashType": "Sha256", "Hash": DOCUMENT, "DocumentVersion": "1", "LatestVersion": "1", "DefaultVersion": "1"}
    results = {"describe-document": {"Document": info}, "get-document": {"Content": "{}"},
               "describe-document-permission": {"AccountIds": []}}
    monkeypatch.setattr(controller, "aws", lambda _, action, *args: results[action])
    assert controller.registered(b"{}") == DOCUMENT
    with pytest.raises(admission.RecoveryError, match="differs"):
        controller.registered(b'{"other":true}')
    results["describe-document-permission"]["AccountIds"] = ["All"]
    with pytest.raises(admission.RecoveryError, match="share"):
        controller.registered(b"{}")
    info["LatestVersion"] = "2"
    with pytest.raises(admission.RecoveryError, match="version"):
        controller.registered(b"{}")


def test_failed_review_never_interrupts_services_and_failed_apply_always_restores(monkeypatch):
    images = {name: name + "_image" for name in host.WRITERS}
    original = {name: name + "_id" for name in host.WRITERS}
    monkeypatch.setenv("SSM_Stage", "Apply")
    monkeypatch.setenv("SSM_Review", "37")
    monkeypatch.setenv("SSM_DocumentDigest", DOCUMENT)
    monkeypatch.setattr(host.Path, "read_text", lambda *_: admission.HOST)
    monkeypatch.setattr(host, "verify_services", lambda _: original)
    monkeypatch.setattr(host, "ready", lambda: True)
    monkeypatch.setattr(host, "idle", lambda: None)
    monkeypatch.setattr(host, "container", lambda n: (original[n], images[n], "exited", "0"))
    monkeypatch.setattr(host, "docker", Mock())
    monkeypatch.setattr(host, "restore", Mock())
    monkeypatch.setattr(host, "authorize", Mock(side_effect=admission.RecoveryError("missing_review")))
    with pytest.raises(admission.RecoveryError, match="missing_review"):
        host.run(images, SOURCE, "")
    host.docker.assert_not_called()
    monkeypatch.setattr(host, "authorize", Mock())
    monkeypatch.setattr(host, "execute", Mock(side_effect=[{"delete_rows": 805}, ValueError("provider")]))
    with pytest.raises(ValueError, match="provider"):
        host.run(images, SOURCE, "")
    assert [call.args[-1] for call in host.docker.call_args_list] == list(original.values())
    host.restore.assert_called_once_with(images, original)
    host.docker.reset_mock()
    monkeypatch.setattr(host, "execute", Mock(side_effect=[{"deleted": 805}, {"stage": "Inspect", "deleted": 805}]))
    assert host.run(images, SOURCE, "") == {"stage": "Apply", "deleted": 805, "reused": True}
    host.docker.assert_not_called()


def test_timed_out_client_cannot_leave_maintenance_writer_running(monkeypatch):
    identity = "c" * 64
    monkeypatch.setattr(host, "docker", Mock(side_effect=[identity, identity, ""]))
    monkeypatch.setattr(host.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("docker", 210)))
    with pytest.raises(subprocess.TimeoutExpired):
        host.maintenance({"academy-api": "fixture"}, [], "")
    assert host.docker.call_args_list[1].args == ("rm", "--force", identity)
    assert host.docker.call_args_list[2].args[-1] == "id=" + identity
    with pytest.raises(admission.RecoveryError, match="live_api_read_only"):
        host.execute("Apply", {}, "", "37", DOCUMENT)


def test_partial_storage_recovery_and_foreign_key_rejection(monkeypatch):
    client = Mock()
    monkeypatch.setattr(recovery.Command, "_r2_storage_client", lambda: client)
    key = "tenants/1662/reviewed"
    row = {"Key": key, "Size": 3, "ETag": "original", "LastModified": recovery.START}
    case = {"objects": [admission.digest([key, "original", 3]), admission.digest(["already-gone", "x", 4])]}

    def pages(operation):
        def paginate(Bucket, Prefix):
            assert Bucket == "academy-development-artifacts"
            yield {}
            if operation == "list_objects_v2" and Prefix == "tenants/1662/":
                yield {"Contents": [row]}
        return Mock(paginate=paginate)

    monkeypatch.setattr(recovery.settings, "R2_STORAGE_BUCKET", "academy-development-artifacts")
    client.get_paginator.side_effect = pages
    assert recovery.inspect_storage(case)[1] == [key]
    for field, value in (("Key", "tenants/1663/other"), ("ETag", "other"), ("Size", 7), ("LastModified", NOW)):
        original = row[field]
        row[field] = value
        with pytest.raises(admission.RecoveryError, match="storage"):
            recovery.inspect_storage(case)
        row[field] = original
    client.delete_objects.assert_not_called()
    cache = Mock()
    monkeypatch.setattr(recovery, "cache_keys", lambda _: (cache, ["test"], 1))
    client.delete_objects.return_value = {"Errors": [{"Code": "InternalError"}]}
    with pytest.raises(admission.RecoveryError, match="storage_partial"):
        recovery.remove_external(case, {"jobs": []})
    cache.delete.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_postgres_readback_failure_rolls_back_then_same_receipt_is_reused(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL maintenance lock test")
    assert "test" in connection.settings_dict["NAME"]
    target = Tenant.objects.create(code="qa-rehearsal-1662", name="Test")
    control = Tenant.objects.create(code="qa-neighbour-1662", name="Neighbour")
    phases = [("tenant", Tenant.objects.filter(pk=target.pk))]
    deleted, modified, _ = recovery.census(phases)
    case = {"source": SOURCE, "per_model_counts": {m._meta.label: len(pks) for m, pks in deleted.items()}}
    monkeypatch.setattr(recovery, "original_scope", lambda _: (phases, deleted, modified, {}))
    for name in ("authorize", "isolated", "check_cross", "remove_external"):
        monkeypatch.setattr(recovery, name, Mock())
    monkeypatch.setattr(recovery.Command, "_non_database_residue", lambda **kwargs: {"listeners": 0, "processes": 0})
    monkeypatch.setattr(recovery, "check_retired", Mock(side_effect=ValueError("postcondition")))
    with pytest.raises(ValueError, match="postcondition"):
        recovery.execute("Apply", case, "37", DOCUMENT)
    assert Tenant.objects.filter(pk=target.pk).exists()
    assert not OpsAuditLog.objects.filter(action=recovery.ACTION).exists()
    monkeypatch.setattr(recovery, "check_retired", lambda *_: {"retained": 58})
    for stage in ("Apply", "Apply", "Inspect"):
        assert recovery.execute(stage, case, "37", DOCUMENT) == {"retained": 58}
    assert not Tenant.objects.filter(pk=target.pk).exists() and Tenant.objects.filter(pk=control.pk).exists()
    assert OpsAuditLog.objects.filter(action=recovery.ACTION).count() == 1
    assert recovery.remove_external.call_count == 2
