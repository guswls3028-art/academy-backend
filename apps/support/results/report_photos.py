"""School report originals are independent of optional score entries."""

from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.domains.results.models import SchoolReportPhoto


def active_photos(tenant, term=None):
    photos = SchoolReportPhoto.objects.filter(
        tenant=tenant, student__tenant=tenant, student__deleted_at__isnull=True,
        evidence_file__tenant=tenant, evidence_file__scope="student",
        evidence_file__student_ps=F("student__ps_number"),
        evidence_file__r2_key__startswith=f"tenants/{tenant.pk}/students/",
    )
    if term is not None:
        if term.source != "school_exam":
            return photos.none()
        photos = photos.filter(**term.as_dict())
    return photos


def ocr_state(photo):
    if photo.ocr_status == "pending" and photo.ocr_requested_at < timezone.now() - timedelta(minutes=15):
        return "failed"
    return photo.ocr_status


def serialize_original(photo, *, staff):
    file = photo.evidence_file
    result = {
        "id": file.pk, "r2_key": file.r2_key, "original_name": file.original_name,
        "size_bytes": file.size_bytes, "content_type": file.content_type, "status": "pending",
    }
    if staff:
        result.update(photo_ocr_status=ocr_state(photo), photo_ocr_text=photo.ocr_text)
    return result


@transaction.atomic
def retry_ocr(tenant, file_id):
    from rest_framework.exceptions import NotFound

    photo = active_photos(tenant).select_for_update(of=("self",)).filter(evidence_file_id=file_id).first()
    if not photo:
        raise NotFound("성적표 원본을 찾을 수 없습니다.")
    if ocr_state(photo) == "failed":
        photo.ocr_attempt = uuid4()
        photo.ocr_requested_at = timezone.now()
        photo.ocr_status = "pending"
        photo.save(update_fields=["ocr_attempt", "ocr_requested_at", "ocr_status"])
        schedule_ocr(photo)
    return photo


def schedule_ocr(photo):
    from apps.support.results.report_photo_jobs import publish_ocr

    transaction.on_commit(lambda: publish_ocr(photo.tenant_id, photo.pk, photo.ocr_attempt), robust=True)
