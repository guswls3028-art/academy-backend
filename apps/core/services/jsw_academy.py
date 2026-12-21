"""Access to Jeongseongwon features on an already resolved tenant."""
import os

from apps.core.models import Program


TENANT_ID = 12
TENANT_CODE = "jeongseongwon-lab"


def jsw_enabled(tenant):
    if not tenant or not tenant.is_active:
        return False
    if tenant.pk == TENANT_ID and tenant.code == TENANT_CODE:
        return True
    # Synthetic canary tenants cannot opt in outside isolated development.
    if os.environ.get("ACADEMY_RUNTIME_ENV") != "development" or not tenant.code.startswith("qa-"):
        return False
    flags = Program.objects.filter(tenant=tenant, is_active=True).values_list("feature_flags", flat=True).first()
    return isinstance(flags, dict) and flags.get("jsw_academy") is True


def teacher_drafts_enabled(tenant):
    if jsw_enabled(tenant):
        return True
    # Keep ordinary QA screens unchanged while exercising the teacher workflow on a sealed FE run.
    return bool(tenant and tenant.is_active and os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
                and tenant.code.startswith("qa-ymath-realuse-fe-")
                and Program.objects.filter(tenant=tenant, is_active=True,
                                           feature_flags__teacher_drafts_qa=True).exists())


def question_fields(label):
    """Keep legacy labels intact and split an explicit printable source reference once."""
    kind, sep, source = label.partition(" | ")
    return (kind.strip(), source.strip()) if sep else (label, "")


def school_key(student):
    field = {"HIGH": "high_school", "MIDDLE": "middle_school", "ELEMENTARY": "elementary_school"}.get(student.school_type)
    value = (getattr(student, field, "") or "").strip() if field else ""
    return (student.school_type, value) if value else None
