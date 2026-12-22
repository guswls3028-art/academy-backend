"""Jeongseongwon's exam reports and weekly booklet on an already resolved academy."""
import os

from apps.core.models import Program


TENANT_ID = 12
TENANT_CODE = "jeongseongwon-lab"


def jsw_enabled(tenant):
    if not getattr(tenant, "pk", None) or not tenant.is_active:
        return False
    program = Program.objects.filter(
        tenant_id=tenant.pk, tenant__code=tenant.code, tenant__is_active=True, is_active=True,
    )
    if tenant.pk == TENANT_ID and tenant.code == TENANT_CODE:
        return program.exists()
    # The isolated QA exercises use disposable tenant IDs, never a production identity.
    if os.environ.get("ACADEMY_RUNTIME_ENV") != "development" or not tenant.code.startswith("qa-"):
        return False
    flags = program.values_list("feature_flags", flat=True).first()
    return isinstance(flags, dict) and flags.get("jsw_academy") is True


def question_fields(label):
    """Keep legacy labels intact and split an explicit printable source reference once."""
    kind, sep, source = label.partition(" | ")
    return (kind.strip(), source.strip()) if sep else (label, "")


def school_key(student):
    field = {"HIGH": "high_school", "MIDDLE": "middle_school", "ELEMENTARY": "elementary_school"}.get(student.school_type)
    value = (getattr(student, field, "") or "").strip() if field else ""
    return (student.school_type, value) if value else None
