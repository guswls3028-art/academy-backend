"""Exercise the operator transaction on synthetic rows in the PostgreSQL test database."""

import pytest
from django.db import connection
from apps.core.models import OpsAuditLog, Tenant


@pytest.mark.django_db(transaction=True)
def test_operator_rolls_back_delete_on_failed_readback_and_records_one_success(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("The operator transaction uses PostgreSQL table locks.")
    assert "test" in connection.settings_dict["NAME"]
    from infra.operations.development_1596 import operation
    from infra.operations.development_1596.admission import RecoveryError
    from infra.operations.development_1596.census import census

    target = Tenant.objects.create(id=1596, name="Disposable operator test", code="qa-operator-1596")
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
    scope = {"fixture": True}
    binding = {"controller_source": "b" * 40, "api_digest": "sha256:" + "1" * 64}

    def fixture_census(_):
        phases = [("tenant", Tenant.objects.filter(pk=target.pk))]
        deleted, updated, proof = census(phases)
        return phases, deleted, updated, ids, proof

    def reject(*args, **kwargs):
        raise RecoveryError("simulated_readback_failure")

    monkeypatch.setattr(operation, "isolated", lambda: None)
    monkeypatch.setattr(operation, "external_empty", lambda *args: None)
    monkeypatch.setattr(operation, "subject", fixture_census)
    monkeypatch.setattr(operation, "unchanged_neighbours", lambda _: Tenant.objects.filter(pk=other.pk).count())
    plan = operation.bind_plan(binding, scope, ids, fixture_census(scope)[-1])

    def apply():
        return operation.execute("Apply", binding, scope, plan, "c" * 64, "17")

    monkeypatch.setattr(operation, "verify_approval", reject)
    with pytest.raises(RecoveryError):
        apply()
    assert Tenant.objects.filter(pk=target.pk).exists()
    monkeypatch.setattr(operation, "verify_approval", lambda *args: 17)
    monkeypatch.setattr(operation, "ensure_absent", reject)
    with pytest.raises(RecoveryError):
        apply()
    assert Tenant.objects.filter(pk=target.pk).exists()
    assert not OpsAuditLog.objects.filter(action=operation.ACTION).exists()

    def verify_fixture(*_):
        assert not Tenant.objects.filter(pk=target.pk).exists()
        assert Tenant.objects.filter(pk=other.pk).exists()

    monkeypatch.setattr(operation, "ensure_absent", verify_fixture)
    assert apply()["deleted"] >= 1
    assert apply()["already_committed"]
    assert OpsAuditLog.objects.filter(action=operation.ACTION).count() == 1
    result = operation.execute("Inspect", binding, scope, plan, "c" * 64, "none")
    assert result["primary"] == 0 and result["review"] == 17
