"""Jeongseongwon's academic and contact policies on an already resolved academy."""
import os


TENANT_ID = 12
TENANT_CODE = "jeongseongwon-lab"


def jsw_enabled(tenant):
    if not getattr(tenant, "pk", None) or not getattr(tenant, "is_active", False):
        return False
    production_identity = tenant.pk == TENANT_ID and tenant.code == TENANT_CODE
    if not production_identity and (
        os.environ.get("ACADEMY_RUNTIME_ENV") != "development"
        or not str(getattr(tenant, "code", "")).startswith("qa-")
    ):
        return False
    from apps.core.models import Program

    program = Program.objects.filter(
        tenant_id=tenant.pk, tenant__code=tenant.code, tenant__is_active=True, is_active=True,
    )
    if production_identity:
        return program.exists()
    # The isolated QA exercises use disposable tenant IDs, never a production identity.
    flags = program.values_list("feature_flags", flat=True).first()
    return isinstance(flags, dict) and flags.get("jsw_academy") is True


def default_recipient(tenant, legacy="parent"):
    """Default for ordinary student events. Explicit role choices stay unchanged."""
    return "student" if jsw_enabled(tenant) else legacy


def question_fields(label):
    """Keep legacy labels intact and split an explicit printable source reference once."""
    kind, sep, source = label.partition(" | ")
    return (kind.strip(), source.strip()) if sep else (label, "")


def school_key(student):
    field = {"HIGH": "high_school", "MIDDLE": "middle_school", "ELEMENTARY": "elementary_school"}.get(student.school_type)
    value = (getattr(student, field, "") or "").strip() if field else ""
    return (student.school_type, value) if value else None
