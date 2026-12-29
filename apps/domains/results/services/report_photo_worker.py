"""Tools worker reads only the bound original. OCR never creates or approves scores."""

import io
import logging
from uuid import UUID

from apps.shared.contracts.ai_result import AIResult

logger = logging.getLogger(__name__)


def read_original(file):
    import pytesseract
    from PIL import Image

    from apps.infrastructure.storage.r2 import copy_storage_object_to_file

    with io.BytesIO() as buffer:
        copy_storage_object_to_file(key=file.r2_key, destination=buffer, max_bytes=20 * 1024 * 1024)
        buffer.seek(0)
        with Image.open(buffer, formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 32_000_000:
                raise ValueError("invalid dimensions")
            image.thumbnail((2600, 3400))
            return pytesseract.image_to_string(
                image, lang="kor+eng", config="--psm 6", timeout=45,
            ).replace("\x00", "").strip()[:12000]


def handle_photo(job):
    from apps.core.models import Tenant
    from apps.support.results.report_photos import active_photos

    try:
        tenant_id = int(str(job.tenant_id))
        photo_id = int(str(job.source_id))
        attempt = UUID(str((job.payload or {}).get("attempt")))
    except (TypeError, ValueError, AttributeError):
        return AIResult.failed(job.id, "Invalid report photo scope")
    if job.source_domain != "school_report_photo" or job.id != f"report-photo-{attempt.hex}":
        return AIResult.failed(job.id, "Invalid report photo job")
    tenant = Tenant.objects.filter(pk=tenant_id, is_active=True).first()
    if not tenant:
        return AIResult.failed(job.id, "Inactive report scope")
    current = active_photos(tenant).filter(pk=photo_id, ocr_attempt=attempt, ocr_status="pending")
    photo = current.select_related("evidence_file").first()
    if not photo:
        return AIResult.done(job.id, {"outcome": "obsolete"})
    try:
        text = read_original(photo.evidence_file)
        if not text:
            raise ValueError("no text")
    except Exception:
        if current.update(ocr_status="failed"):
            logger.error("school_report_photo_ocr_failed tenant=%s job=%s", tenant_id, job.id)
            return AIResult.failed(job.id, "Report photo OCR failed")
        return AIResult.done(job.id, {"outcome": "obsolete"})
    saved = current.update(ocr_status="completed", ocr_text=text)
    return AIResult.done(job.id, {"outcome": "completed" if saved else "obsolete"})
