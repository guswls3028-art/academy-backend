from __future__ import annotations


def user_can_read_job(*, user, tenant, job_type: str | None) -> bool:
    """Job payloads and progress are staff-only and unknown types fail closed."""
    # Private review drafts are only readable via their owner-scoped tool endpoint.
    if not (job_type or "").strip() or job_type == "teacher_draft":
        return False
    from apps.core.services.tenant_access import user_has_active_staff_access

    return bool(user_has_active_staff_access(user, tenant))


def user_can_read_ppt_job(*, user, job) -> bool:
    """New PPT jobs belong to their submitting staff member; legacy jobs keep their prior access."""
    owner_user_id = (job.payload or {}).get("owner_user_id")
    return owner_user_id is None or str(owner_user_id) == str(user.pk)


def can_read_course_import(*, user, job) -> bool:
    """Extra owner check for reviewed lecture files on every staff job endpoint."""
    if job.job_type != "excel_parsing":
        return True
    payload = job.payload or {}
    if "course_import" not in payload and payload.get("password_mode") != "reviewed_course_v1":
        return True
    descriptor = payload.get("course_import")
    return bool(user and user.pk and isinstance(descriptor, dict) and descriptor.get("actor") == user.pk)
