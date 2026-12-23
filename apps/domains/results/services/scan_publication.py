"""Release just the teacher-reviewed initial paper through authenticated page reads."""

import re
from dataclasses import dataclass
from io import BytesIO

from django.utils.crypto import salted_hmac

from apps.core.models import TenantMembership
from apps.domains.results.models import ExamAttempt, ScanPublication
from apps.support.results.admin_exam_result_detail_dependencies import completed_exam_scan

_KEY = re.compile(r"tenants/([0-9]+)/ai/submissions/([0-9]+)/[a-fA-F0-9]{32}\.[a-zA-Z0-9]{1,12}")
_PACKET = re.compile(r"H1:[1-9][0-9]{0,18}:[0-9A-F]{14}:1([234]):[0-9A-F]{20}")


@dataclass(frozen=True)
class Paper:
    key: str
    pages: int
    source: str
    version: str
    published: bool

    def settings(self):
        return {"pages": self.pages, "version": self.version, "published": self.published}


def paper_for(*, result, tenant, student_only=False):
    if not result or not result.attempt_id or result.target_type != "exam":
        return None
    decision = ScanPublication.objects.filter(result_id=result.pk).first()
    if student_only and not (decision and decision.published):
        return None
    enrollment = result.enrollment
    if (
        not enrollment or enrollment.tenant_id != tenant.pk or enrollment.status != "ACTIVE"
        or not enrollment.lecture.is_active or enrollment.lecture.tenant_id != tenant.pk
        or enrollment.student.tenant_id != tenant.pk or enrollment.student.deleted_at is not None
    ):
        return None
    attempt = ExamAttempt.objects.initial().filter(
        pk=result.attempt_id, exam__tenant=tenant, exam_id=result.target_id,
        enrollment_id=enrollment.pk, is_representative=True,
    ).first()
    if not attempt or not attempt.submission_id:
        return None
    scan = completed_exam_scan(
        tenant_id=tenant.pk, submission_id=attempt.submission_id, exam_id=result.target_id,
        enrollment_id=result.enrollment_id,
    )
    match = scan and _KEY.fullmatch(scan.file_key or "")
    if not match or match.group(1) != str(tenant.pk):
        return None
    if match.group(2) != str(scan.pk):
        from apps.support.results.admin_exam_result_detail_dependencies import verified_rotation_source

        if not verified_rotation_source(scan, result, tenant):
            return None
    pages = 1
    payload = scan.payload if isinstance(scan.payload, dict) else {}
    if "packet_front" in payload:
        marker = _PACKET.fullmatch(str(payload["packet_front"]))
        if not marker:
            return None
        pages = int(marker.group(1))
    identity = (
        tenant.pk, result.pk, result.target_id, result.updated_at, enrollment.pk, enrollment.student_id,
        enrollment.student.user_id, attempt.pk, attempt.current_fact_after_id, scan.pk, scan.file_key,
        scan.updated_at, pages,
    )
    source = salted_hmac("scan.source.v1", repr(identity), algorithm="sha256").hexdigest()
    published = bool(decision and decision.published and decision.reviewed_source == source)
    if student_only and not published:
        return None
    revision = str(decision.revision) if decision else ""
    version = salted_hmac("scan.version.v1", source + revision, algorithm="sha256").hexdigest()
    return Paper(scan.file_key, pages, source, version, published)


def offer_to_student(request, tenant, student, result):
    if (
        not student.user_id or student.user_id != getattr(getattr(request, "user", None), "pk", None)
        or student.tenant_id != tenant.pk
        or result.enrollment.student_id != student.pk or getattr(request, "student_support_session", None) is not None
    ):
        return None
    paper = paper_for(result=result, tenant=tenant, student_only=True)
    if paper and TenantMembership.objects.filter(
        tenant=tenant, user=request.user, role="student", user__is_active=True, is_active=True,
    ).exists():
        return {"pages": paper.pages, "version": paper.version}
    return None


def read_page(paper, number):
    """Render only visible pixels. Never forward PDF actions, image metadata or storage addresses."""
    from PIL import Image, ImageOps

    from apps.infrastructure.storage.r2 import read_ai_submission

    if not 1 <= number <= paper.pages:
        raise ValueError("Page out of range")
    data = read_ai_submission(key=paper.key, limit=10 * 1024 * 1024)
    if data.startswith(b"%PDF-"):
        from academy.adapters.tools.pymupdf_renderer import PdfBytesDocument

        with PdfBytesDocument(data) as doc:
            if doc.page_count() != paper.pages:
                raise ValueError("Unexpected page count")
            width, height = doc.page_size(number - 1)
            if not 20 <= min(width, height) or max(width, height) > 5000:
                raise ValueError("Unexpected page size")
            return doc.render_page_bytes(number - 1, zoom=2400 / max(width, height), jpg_quality=90)
    with Image.open(BytesIO(data)) as image:
        if paper.pages != 1 or image.width * image.height > 25_000_000 or getattr(image, "n_frames", 1) != 1:
            raise ValueError("Unexpected image size")
        image.thumbnail((2400, 2400))
        pixels = ImageOps.exif_transpose(image).convert("RGB")
        output = BytesIO()
        pixels.info.clear()
        pixels.save(output, "JPEG", quality=90)
        return "image/jpeg", output.getvalue()
