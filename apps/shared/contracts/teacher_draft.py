"""Only opaque, tenant-owned input references may travel through the AI queue."""
import re


def owned_input(payload: dict, tenant_id) -> str:
    key = str(payload.get("draft_input_key") or "")
    tenant = str(tenant_id or "")
    if (tenant.isdecimal() and payload.get("tenant_id") == tenant
            and re.fullmatch(rf"tenants/{tenant}/tools/teacher-draft/tmp/[a-f0-9]{{32}}\.json", key)):
        return key
    return ""
