"""Exercise the operator transaction on synthetic rows in the PostgreSQL test database."""

import json
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from django.apps import apps
from django.db import connection

from apps.core.models import OpsAuditLog, Tenant


@pytest.mark.django_db(transaction=True)
def test_operator_rolls_back_delete_on_failed_readback_and_records_one_success(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("The operator transaction uses PostgreSQL table locks.")
    assert "test" in connection.settings_dict["NAME"]
    from infra.operations.development_1628 import operation
    from infra.operations.development_1628.admission import RecoveryError
    from infra.operations.development_1628.census import census

    target = Tenant.objects.create(id=1628, name="Disposable operator test", code="qa-operator-1628")
    other = Tenant.objects.create(name="Separate control", code="qa-operator-control")
    ids = {
        "users": [],
        "retained": [],
        "automatic": [],
        "sender": other.pk,
        "jobs": [],
        "results": [],
        "confirmations": [],
    }
    scope = json.loads(Path(operation.__file__).with_name("case.json").read_text(encoding="utf8"))
    assert operation.ACTION == "development.qa.operator1628"
    assert (operation.TENANT, operation.CROSS) == (1628, 1629)
    for field, value in (("tenant", other.pk), ("cross_tenant", 1628), ("weekly_outboxes", [9757, 9759])):
        with pytest.raises(RecoveryError, match="unrecognized_case"):
            operation.subject({**scope, field: value})
    # Even the expected primary key must not authorize a different tenant code.
    with pytest.raises(RecoveryError, match="wrong_academy_identity"):
        operation.subject(scope)

    document = "c" * 64
    binding = {"controller_source": "b" * 40, "api_digest": "sha256:" + "1" * 64}
    events = apps.get_model("video", "VideoOpsEvent")

    def fixture_census(_):
        phases = [("tenant", Tenant.objects.filter(pk=target.pk))]
        deleted, updated, proof = census(phases)
        assert updated.get(events) == set()
        return phases, deleted, updated, ids, proof

    def control_count_under_lock(_):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() AND relation = %s::regclass "
                "AND mode = 'ShareRowExclusiveLock' AND granted",
                [events._meta.db_table],
            )
            assert cursor.fetchone() == (1,)
        return Tenant.objects.filter(pk=other.pk).count()

    def reject(*args, **kwargs):
        raise RecoveryError("simulated_readback_failure")

    monkeypatch.setattr(operation, "isolated", lambda: None)
    external = Mock()
    monkeypatch.setattr(operation, "external_empty", external)
    monkeypatch.setattr(operation, "subject", fixture_census)
    monkeypatch.setattr(operation, "unchanged_neighbours", control_count_under_lock)
    plan = operation.bind_plan(binding, scope, ids, fixture_census(scope)[-1])

    def apply(plan_id=plan, document_id=document):
        return operation.execute("Apply", binding, scope, plan_id, document_id, "17")

    def assert_intact():
        assert Tenant.objects.filter(pk__in=(target.pk, other.pk)).count() == 2
        assert not OpsAuditLog.objects.filter(action=operation.ACTION).exists()

    monkeypatch.setattr(operation, "verify_approval", reject)
    preview = operation.execute("Plan", binding, scope, "none", document, "none")
    assert (preview["target"], preview["original_run"], preview["plan"]) == (1628, 47231040503, plan)
    assert external.call_args_list == [call(1628, []), call(1629, [])]
    with pytest.raises(RecoveryError, match="simulated_readback_failure"):
        apply()
    assert_intact()

    approve = Mock(return_value=17)
    monkeypatch.setattr(operation, "verify_approval", approve)
    with pytest.raises(RecoveryError, match="plan_changed_since_review"):
        apply(plan_id="a" * 64)
    assert_intact()

    # Drift between the pre-lock and locked censuses must abort before deletion.
    original = fixture_census(scope)
    changed = (*original[:-1], {**original[-1], "delete_ids_sha256": "0" * 64})
    with monkeypatch.context() as scoped:
        scoped.setattr(operation, "subject", Mock(side_effect=[original, changed]))
        with pytest.raises(RecoveryError, match="locked_census_changed"):
            apply()
    assert_intact()

    def reject_after_delete(*_):
        assert not Tenant.objects.filter(pk=target.pk).exists()
        reject()

    monkeypatch.setattr(operation, "ensure_absent", reject_after_delete)
    with pytest.raises(RecoveryError, match="simulated_readback_failure"):
        apply()
    assert_intact()

    def verify_fixture(*_):
        assert not Tenant.objects.filter(pk__in=(1628, 1629)).exists()
        assert Tenant.objects.filter(pk=other.pk).exists()

    monkeypatch.setattr(operation, "ensure_absent", verify_fixture)
    assert apply()["deleted"] == preview["delete_rows"] >= 1
    approve.assert_called_with("17", binding["controller_source"], plan, document)
    receipt = OpsAuditLog.objects.get(action=operation.ACTION).payload
    assert (receipt["original_run"], receipt["plan"], receipt["document"]) == (47231040503, plan, document)
    assert receipt["weekly_outboxes"] == [9757, 9758]
    for bad_plan, bad_document in ((plan, "d" * 64), ("a" * 64, document)):
        with pytest.raises(RecoveryError, match="absent_without_matching_operator_receipt"):
            apply(bad_plan, bad_document)
        with pytest.raises(RecoveryError, match="receipt_for_different_plan"):
            operation.execute("Inspect", binding, scope, bad_plan, bad_document, "none")
    external.reset_mock()
    assert apply()["already_committed"]
    assert OpsAuditLog.objects.filter(action=operation.ACTION).count() == 1
    result = operation.execute("Inspect", binding, scope, plan, document, "none")
    assert external.call_args_list == [call(1628, []), call(1629, [])] * 2
    assert result["primary"] == result["cross"] == result["common_visible"] == 0
    assert (result["review"], result["retained"]) == (17, 23)
