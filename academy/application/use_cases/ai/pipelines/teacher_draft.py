"""Private teacher proposals. The consumer deletes input only after its terminal DB write."""
import base64
import json
import logging
from pathlib import Path

from academy.adapters.ai.storage.downloader import cleanup_tmp_for_path, download_r2_key_to_tmp
from apps.shared.contracts.ai_result import AIResult
from apps.shared.contracts.teacher_draft import owned_input

logger = logging.getLogger(__name__)


def handle_teacher_draft(job):
    from django.contrib.auth import get_user_model

    from academy.adapters.ai.teacher_draft import generate_teacher_draft
    from apps.core.models import Tenant
    from apps.core.services.learning_features import learning_features_enabled
    from apps.core.services.tenant_access import user_has_active_staff_access
    from apps.core.tenant.context import clear_current_tenant, get_current_tenant, set_current_tenant
    from apps.domains.ai.services.quota import consume_ai_quota

    payload = job.payload or {}
    key = owned_input(payload, job.tenant_id)
    task = payload.get("task")
    user_id = payload.get("request_user_id")
    if not key or not str(user_id or "").isdecimal() or task not in ("grading", "feedback", "reply", "clinic", "assistant"):
        return AIResult.failed(job.id, "invalid teacher draft")
    previous = get_current_tenant()
    path = None
    try:
        tenant = Tenant.objects.get(pk=job.tenant_id, is_active=True)
        if previous is not None and previous.pk != tenant.pk:
            raise ValueError
        set_current_tenant(tenant)
        user = get_user_model().objects.get(pk=user_id, is_active=True)
        if not learning_features_enabled(tenant) or not user_has_active_staff_access(user, tenant):
            return AIResult.failed(job.id, "teacher access changed")
        path = download_r2_key_to_tmp(r2_key=key, job_id=job.id)
        if Path(path).stat().st_size > 5_000_000:
            raise ValueError
        data = json.loads(Path(path).read_bytes())
        photo = base64.b64decode(data["photo"], validate=True) if "photo" in data else None
        consume_ai_quota(kind="teacher_draft", cost=2 if photo else 1)
        result = generate_teacher_draft(task, data["context"], image=photo, mime="image/jpeg" if photo else "")
        return AIResult.done(job.id, {**result, "review_status": "teacher_review_required"})
    except Exception as exc:
        logger.error("Teacher draft failed job_id=%s tenant_id=%s task=%s cause=%s",
                     job.id, job.tenant_id, task, type(exc).__name__)
        return AIResult.failed(job.id, "teacher draft failed")
    finally:
        if previous is not None:
            set_current_tenant(previous)
        else:
            clear_current_tenant()
        cleanup_tmp_for_path(path)
