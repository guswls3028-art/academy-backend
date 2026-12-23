from __future__ import annotations

from apps.infrastructure.storage import r2


def reply_image_namespace(tenant_id: int, post_id: int) -> str:
    return f"tenants/{tenant_id}/community/posts/{post_id}/reply-uploads/"


def resource_file_in_scope(attachment) -> bool:
    prefix = f"tenants/{attachment.tenant_id}/community/posts/{attachment.post_id}/"
    return (
        attachment.r2_key.startswith(prefix) and ".." not in attachment.r2_key.split("/")
        and not attachment.r2_key.startswith(prefix + "reply-uploads/")
    )


def build_attachment_download_url(
    attachment,
    *,
    expires_in: int = 3600,
    force_download: bool = True,
) -> str | None:
    """Build the canonical presigned URL for a community attachment."""
    r2_key = getattr(attachment, "r2_key", "")
    if not r2_key or getattr(attachment, "watermark_level", None):
        return None

    kwargs = {
        "key": r2_key,
        "expires_in": expires_in,
        "content_type": getattr(attachment, "content_type", None) or None,
    }
    if force_download:
        kwargs["filename"] = getattr(attachment, "original_name", "") or None
    return r2.generate_presigned_get_url_storage(**kwargs)
