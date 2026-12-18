"""External press links are stored as supplied. The API never fetches the URL."""
import os
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_domain_name

GODMIN_ID = 11
GODMIN_CODE = "godmin"


def press_enabled(tenant):
    return tenant.is_active and (
        (tenant.pk == GODMIN_ID and tenant.code == GODMIN_CODE)
        or (os.environ.get("ACADEMY_RUNTIME_ENV") == "development" and tenant.code.startswith("qa-"))
    )


def validate_article_url(value):
    try:
        URLValidator(schemes=["https"])(value)
        link = urlsplit(value)
        validate_domain_name(link.hostname)
        if link.username is not None or link.port == 0 or "\\" in value or not value.isprintable():
            raise ValueError
    except (ValueError, ValidationError):
        raise ValidationError("기사 원문의 올바른 https:// 주소를 입력해주세요.") from None
