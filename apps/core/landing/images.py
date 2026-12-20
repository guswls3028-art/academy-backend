"""Keep tenant-owned landing image keys in storage and sign them only for display."""
from __future__ import annotations

import re
from copy import deepcopy
from urllib.parse import unquote, urlsplit

from django.conf import settings


class InvalidLandingImage(ValueError):
    pass


def _image_reference(value, tenant_id: int) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or "\\" in value or value.strip() != value:
        raise InvalidLandingImage
    if value.startswith("/") and not value.startswith("//"):
        return value  # Local static assets.
    key = value
    if value.startswith(("http://", "https://")):
        endpoint = urlsplit(settings.R2_ENDPOINT or "")
        bucket = settings.R2_ADMIN_BUCKET
        try:
            url = urlsplit(value)
        except ValueError as exc:
            raise InvalidLandingImage from exc
        if not url.hostname or url.username or url.password:
            raise InvalidLandingImage
        if endpoint.netloc and url.netloc == endpoint.netloc and url.path.startswith(f"/{bucket}/"):
            key = unquote(url.path[len(bucket) + 2:])
        elif endpoint.netloc and url.netloc == f"{bucket}.{endpoint.netloc}":
            key = unquote(url.path.removeprefix("/"))
        elif endpoint.hostname and (
            url.hostname == endpoint.hostname or url.hostname.endswith(f".{endpoint.hostname}")
        ):
            raise InvalidLandingImage
        else:
            return value  # Preserve external images without signing them.

    # Versioned uploads and the exact legacy forms. Never sign an arbitrary R2 key.
    if not re.fullmatch(
        rf"landing/{tenant_id}/(?:assets/[a-f0-9]{{32}}|hero(?:_[0-5])?|logo)\.(?:png|jpe?g|webp|gif)",
        key,
    ):
        raise InvalidLandingImage
    return key


def _map_images(config: dict, transform) -> dict:
    result = deepcopy(config)
    for field in ("hero_image_url", "logo_url"):
        if field in result:
            result[field] = transform(result[field])
    images = result.get("hero_images")
    if isinstance(images, list):
        result["hero_images"] = [transform(value) for value in images]
    item_fields = {"instructor_profile": "photo_url", "hero_carousel": "image_url"}
    for section in result.get("sections") or []:
        if not isinstance(section, dict):
            continue
        field = item_fields.get(section.get("type"))
        if field:
            for item in section.get("items") or []:
                if isinstance(item, dict) and field in item:
                    item[field] = transform(item[field])
    return result


def normalize_image_references(config: dict, *, tenant_id: int) -> dict:
    """Convert previously saved presigned URLs to durable keys before validation."""
    return _map_images(config, lambda value: _image_reference(value, tenant_id))


def resolve_image_urls(config: dict, *, tenant_id: int) -> dict:
    """Never re-sign or disclose invalid legacy storage references."""
    from apps.infrastructure.storage import r2

    signed = {}

    def resolve(value):
        try:
            key = _image_reference(value, tenant_id)
        except InvalidLandingImage:
            return ""
        if not key.startswith("landing/"):
            return key
        if key not in signed:
            signed[key] = r2.generate_presigned_get_url_admin(key=key, expires_in=86400 * 7)
        return signed[key]

    result = _map_images(config, resolve)
    if not isinstance(result.get("hero_images"), list):
        result["hero_images"] = []
    return result
