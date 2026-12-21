"""Store generated exam images without changing previously approved pixels."""

from hashlib import sha256
from io import BytesIO
from typing import Callable


def upload_exam_png(
    upload: Callable,
    *,
    tenant_id: str | int,
    exam_id: str | int,
    category: str,
    filename: str,
    png: bytes,
) -> str:
    """Only the same encoded image may reuse a key, including across retries.

    Callers supply internal category and filename constants, never upload names.
    A worker cannot delete on rollback: another proposal or a copied exam may
    already reference the same object.
    """
    digest = sha256(png).hexdigest()
    key = f"tenants/{tenant_id}/exams/{category}/{exam_id}/{digest}/{filename}"
    upload(fileobj=BytesIO(png), key=key, content_type="image/png")
    return key
