"""Safety boundaries for the two-tenant development incident. No operator, AWS or customer access."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from django.db import connection

from apps.core.models import OpsAuditLog, Tenant
from apps.domains.exams.models import Exam
from apps.domains.lectures.models import Lecture, Session
from infra.operations.development_1628.census import census
from infra.operations.development_1859 import operation, scope
from infra.operations.development_1859.admission import RecoveryError


CASE = json.loads(Path(operation.__file__).with_name("case.json").read_text(encoding="utf8"))
BINDING = {"controller_source": "b" * 40, "release": operation.RELEASE,
           "original_host": CASE["original_host"], "host": "test-host"}


def test_only_original_storage_objects_may_be_removed(monkeypatch):
    client = Mock()
    client.delete_objects.return_value = {"Errors": []}
    state = {"synthetic": (CASE["objects"][0], 12)}
    monkeypatch.setattr(operation, "storage", lambda: (client, state))
    state["changed"] = ("a" * 64, 12)
    with pytest.raises(RecoveryError, match="storage_identity_changed"):
        operation.remove_files(CASE)
    client.delete_objects.assert_not_called()
    del state["changed"]
    with pytest.raises(RecoveryError, match="storage_remaining"):
        operation.remove_files(CASE)
    client.delete_objects.assert_called_once_with(Bucket="academy-development-artifacts",
                                                  Delete={"Objects": [{"Key": "synthetic"}]})
    state.clear()
    operation.remove_files(CASE)
    assert client.delete_objects.call_count == 1


def test_shared_delivery_cache_readback_is_read_only(monkeypatch):
    redis = Mock()
    cache = Mock(return_value=(redis, ["lock"], ["progress"]))
    monkeypatch.setattr(scope, "cache_state", cache)
    monkeypatch.setattr(scope, "owner_id", lambda: 1)
    redis.exists.return_value = 1
    with pytest.raises(RecoveryError, match="outstanding_delivery"):
        scope.delivery_cache_clear(["clinic", "weekly"])
    cache.assert_called_once_with({"owner_id": 1, "messages": ["clinic", "weekly"]})
    redis.exists.assert_called_once_with("lock", "progress")
    redis.exists.return_value = 0
    scope.delivery_cache_clear(["clinic", "weekly"])
    redis.delete.assert_not_called()


@pytest.mark.django_db
def test_preserved_audits_allow_only_expected_nulls_and_keep_worker_receipts():
    tenant = Tenant.objects.create(id=1859, name="Test", code="qa-test-1859")
    audit = OpsAuditLog.objects.create(action="test", target_tenant=tenant, summary="original")
    acks = [OpsAuditLog.objects.create(action=scope.ACTION, payload={"setup_id": scope.SCOPES[1859][1]},
                                       summary=str(i)) for i in range(7)]
    expected = scope.preserved_audits([audit.pk], 1859, [], retired=False)
    tenant.delete()
    assert scope.preserved_audits([audit.pk], 1859, [], retired=True) == expected
    OpsAuditLog.objects.filter(pk=audit.pk).update(summary="changed")
    assert scope.preserved_audits([audit.pk], 1859, [], retired=True) != expected
    acks[0].delete()
    with pytest.raises(RecoveryError, match="missing_preserved_ack"):
        scope.preserved_audits([audit.pk], 1859, [], retired=True)


@pytest.mark.django_db(transaction=True)
def test_dual_recovery_requires_exact_review_rolls_back_and_can_be_inspected(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Operator recovery uses PostgreSQL transaction and table locks.")
    assert "test" in connection.settings_dict["NAME"]
    targets = [Tenant.objects.create(id=tid, code=f"qa-test-{tid}", name=f"Target {tid}") for tid in (1859, 1860)]
    control = Tenant.objects.create(name="Control", code="qa-different-academy")
    lecture = Lecture.objects.create(tenant=targets[0], title="Math", name="Math", subject="MATH")
    session = Session.objects.create(lecture=lecture, order=1, title="Session")
    exam = Exam.objects.create(tenant=targets[0], title="Exam")
    exam.sessions.add(session)
    through = Exam.sessions.through
    link = through.objects.get(exam=exam, session=session)
    for tid in (1859, 1860):
        with pytest.raises(Tenant.DoesNotExist):
            operation.inventory(tid)

    scopes = {t.pk: (t.code, 0) for t in targets}
    ids = {str(t.pk): {"jobs": [], "users": [], "retained": []} for t in targets}
    deleted, modified, facts = census([("test", Tenant.objects.filter(pk__in=scopes))])
    keys = {m._meta.label: sorted(map(str, pks)) for m, pks in deleted.items()}
    assert keys[through._meta.label] == [str(link.pk)]
    with pytest.raises(RecoveryError, match="foreign_exam_link"):
        operation.reviewed_exam_link({**keys, "lectures.Session": []})
    with pytest.raises(RecoveryError, match="unexpected_exam_link_count"):
        operation.reviewed_exam_link({**keys, through._meta.label: []})
    tables = set(deleted) | set(modified)
    mock_targets = (tables, keys, ids)
    doc = "d" * 64
    approved = Mock()
    external = Mock()
    monkeypatch.setattr(operation, "EXPECTED_ROWS", facts["delete_rows"])
    monkeypatch.setattr(operation, "SCOPES", scopes)
    monkeypatch.setattr(operation, "isolated", lambda: None)
    monkeypatch.setattr(operation, "targets", lambda case: mock_targets)
    monkeypatch.setattr(operation, "checked_storage", lambda case: (None, []))
    monkeypatch.setattr(operation, "remove_files", external)
    monkeypatch.setattr(operation, "verify_approval", approved)
    monkeypatch.setattr(operation.Command, "_delete_scenario_tenant", staticmethod(lambda tenant: tenant.delete()))

    def invoke(stage, plan="none", document=doc):
        return operation.execute(stage, BINDING, CASE, plan, document, "17" if stage == "Apply" else "none")

    def intact():
        assert Tenant.objects.filter(pk__in=[1859, 1860, control.pk]).count() == 3
        assert through.objects.filter(pk=link.pk).exists()
        assert not OpsAuditLog.objects.filter(action=operation.ACTION).exists()

    plan = invoke("Plan")["plan"]
    intact()
    with pytest.raises(RecoveryError, match="no_completed_receipt"):
        invoke("Inspect", plan)
    approved.side_effect = RecoveryError("review_denied")
    with pytest.raises(RecoveryError, match="review_denied"):
        invoke("Apply", plan)
    approved.side_effect = None
    with pytest.raises(RecoveryError, match="wrong_plan"):
        invoke("Apply", "c" * 64)
    with monkeypatch.context() as scoped:
        drift = (tables, {**keys, "core.Tenant": ["1859", str(control.pk)]}, ids)
        scoped.setattr(operation, "targets", Mock(side_effect=[mock_targets, drift]))
        with pytest.raises(RecoveryError, match="changed_under_lock"):
            invoke("Apply", plan)
    intact()
    external.assert_not_called()

    def readback(*args):
        assert not Tenant.objects.filter(pk__in=[1859, 1860]).exists()
        assert not through.objects.filter(pk=link.pk).exists()
        assert Tenant.objects.filter(pk=control.pk).exists()

    def fail_readback(*args):
        readback()
        raise RecoveryError("readback_failed")

    monkeypatch.setattr(operation, "check_database", fail_readback)
    with pytest.raises(RecoveryError, match="readback_failed"):
        invoke("Apply", plan)
    intact()
    external.assert_not_called()
    monkeypatch.setattr(operation, "check_database", readback)
    monkeypatch.setattr(operation, "check_zero", fail_readback)
    with pytest.raises(RecoveryError, match="readback_failed"):
        invoke("Apply", plan)
    external.assert_called_once_with(CASE)
    intact()
    monkeypatch.setattr(operation, "check_zero", readback)
    assert invoke("Apply", plan)["deleted"] == facts["delete_rows"]
    approved.assert_called_with("17", BINDING["controller_source"], plan, doc)
    with pytest.raises(RecoveryError, match="different_authorization"):
        invoke("Inspect", plan, "e" * 64)
    assert invoke("Inspect", plan)["tenants"] == 0
    external.reset_mock()
    assert invoke("Apply", plan)["review"] == 17
    external.assert_not_called()
    assert OpsAuditLog.objects.filter(action=operation.ACTION).count() == 1
