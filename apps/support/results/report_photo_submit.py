"""Upload first, then bind metadata, scope and consumption in one transaction."""

import io
import re

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.domains.messaging.security import build_recipient_fingerprint_candidates
from apps.domains.messaging.selectors import notification_logs_for_business_tenant
from apps.domains.results.models import ReportPhotoGrant, SchoolReportPhoto
from apps.support.inventory.student_dependencies import student_storage_namespace_has_legacy_conflict
from apps.support.messaging.report_photo_delivery import digest_token
from apps.support.results.parent_comment_dependencies import get_request_student, is_request_parent
from apps.support.results.report_photos import active_photos, schedule_ocr
from apps.support.results.school_reports import SchoolReportTerm, _account_access, _active_students, _term_scores
from apps.support.students.namespace_lock import lock_student_creation_tenant_reference

BAD_LINK = "제출 링크를 사용할 수 없습니다. 최근 안내를 다시 열거나 로그인 후 제출해 주세요."
MAX_BYTES = 20 * 1024 * 1024


def link_scope(tenant, raw, *, lock=False):
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw):
        raise NotFound(BAD_LINK)
    grants = ReportPhotoGrant.objects.filter(tenant=tenant, digest=digest_token(raw), expires_at__gt=timezone.now())
    grant = grants.first()
    if grant is None:
        raise NotFound(BAD_LINK)
    students = _active_students(tenant).filter(
        pk=grant.student_id, user_id=grant.recipient_user_id, uses_identifier=False,
        user__in=_account_access(tenant).values("user_id"),
    )
    student = (students.select_for_update() if lock else students).first()
    if lock:
        grant = grants.select_for_update().filter(pk=grant.pk).first()
    if not grant or not student or not student.phone or not notification_logs_for_business_tenant(tenant).filter(
        business_idempotency_key=grant.business_key, message_mode="alimtalk", target_type="student",
        target_id=str(grant.student_id), status="sent", success=True,
        recipient_fingerprint__in=build_recipient_fingerprint_candidates(student.phone),
    ).exists():
        raise NotFound(BAD_LINK)
    return student, SchoolReportTerm(grant.academic_year, grant.semester, grant.exam_round), grant


def authenticated_scope(request, *, lock=False):
    if getattr(request, "student_support_session", None) is not None:
        raise PermissionDenied()
    student = get_request_student(request, for_update=lock)
    parent = is_request_parent(request)
    selected = request.data.get("selected_student_id")
    if (not student or (parent and str(selected) != str(student.pk))
            or (not parent and selected is not None)):
        raise PermissionDenied("제출할 학생을 다시 선택해 주세요.")
    from apps.support.results.school_reports import SchoolReportTermSerializer

    body = SchoolReportTermSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    term = body.term()
    if term.source != "school_exam":
        raise ValidationError({"detail": "내신 성적표만 사진으로 제출할 수 있습니다."})
    return student, term, None


def is_received(tenant, student, term, grant):
    return bool(
        (grant and grant.used_at)
        or active_photos(tenant, term).filter(student=student).exists()
        or _term_scores(tenant, term).filter(student=student, direct_entry=False).exists()
    )


def checked_photo(file):
    from PIL import Image, ImageOps

    if not file or not 0 < file.size <= MAX_BYTES:
        raise ValidationError({"detail": "20MB 이하의 사진 한 장을 선택해 주세요."})
    try:
        with Image.open(file, formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 32_000_000 or getattr(image, "n_frames", 1) != 1:
                raise ValueError
            # Decode and normalize orientation. Never retain GPS, EXIF or trailing payloads.
            image.load()
            ImageOps.exif_transpose(image, in_place=True)
            output = io.BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=94, subsampling=0)
            if output.tell() > MAX_BYTES:
                raise ValueError
            return SimpleUploadedFile("school-report.jpg", output.getvalue(), content_type="image/jpeg")
    except (Image.DecompressionBombError, ValueError, OSError, SyntaxError) as exc:
        raise ValidationError({"detail": "사진을 확인할 수 없습니다. JPG, PNG 또는 WebP 한 장을 다시 선택해 주세요."}) from exc


def submit(request, *, public):
    from apps.domains.inventory.r2_path import build_r2_key, safe_filename
    from apps.domains.inventory.views import _attach_inventory_upload, _persist_inventory_upload, _InventoryUploadFailure

    tenant = request.tenant
    if not tenant or not tenant.is_active:
        raise NotFound(BAD_LINK)

    def resolve(lock=False):
        if public:
            return link_scope(tenant, request.data.get("token"), lock=lock)
        return authenticated_scope(request, lock=lock)

    student, term, grant = resolve()
    label = "기말고사" if term.exam_round == "second" else "중간고사"
    result = {"exam_label": f"{term.academic_year}학년도 {term.semester}학기 {label}", "status": "submitted"}
    if is_received(tenant, student, term, grant):
        return result
    if public and not request.FILES and request.content_type.split(";")[0] == "application/json":
        return {**result, "status": "ready"}
    if set(request.FILES) != {"file"} or len(request.FILES.getlist("file")) != 1:
        raise ValidationError({"detail": "성적표 사진 한 장을 선택해 주세요."})
    if not student.ps_number:
        raise PermissionDenied("학생 정보를 확인할 수 없습니다.")
    file = checked_photo(request.FILES["file"])
    key = build_r2_key(
        tenant_id=tenant.pk, scope="student", student_ps=student.ps_number,
        file_name=safe_filename(file.name),
    )

    @transaction.atomic
    def attach(**kwargs):
        lock_student_creation_tenant_reference(tenant_id=tenant.pk)
        try:
            owner, current, invitation = resolve(lock=True)
        except (NotFound, PermissionDenied) as exc:
            raise _InventoryUploadFailure(status=403, detail=BAD_LINK) from exc
        if (owner.pk != student.pk or owner.ps_number != student.ps_number or current != term
                or student_storage_namespace_has_legacy_conflict(
                    tenant_id=tenant.pk, student_id=owner.pk, ps_number=owner.ps_number,
                )):
            raise _InventoryUploadFailure(status=409, detail="학생 정보가 변경되었습니다. 다시 확인해 주세요.")
        if is_received(tenant, owner, term, invitation):
            raise _InventoryUploadFailure(status=409, detail="이미 접수한 성적표입니다.", code="already_received")
        inventory, rows = _attach_inventory_upload(**kwargs)
        origin = "link" if invitation else ("parent" if is_request_parent(request) else "student")
        photo = SchoolReportPhoto.objects.create(
            tenant=tenant, student=owner, origin=origin, evidence_file=inventory, **term.as_dict(),
        )
        ReportPhotoGrant.objects.filter(
            tenant=tenant, student=owner, used_at=None, **term.as_dict(),
        ).update(used_at=timezone.now())
        schedule_ocr(photo)
        return inventory, rows

    try:
        _persist_inventory_upload(
            tenant=tenant, scope="student", student_ps=student.ps_number, scope_student=student,
            file_obj=file, folder=None, r2_key=key, display_name=result["exam_label"] + " 성적표",
            description="", icon="image", validated_scores=None, attach=attach,
        )
    except _InventoryUploadFailure as exc:
        if exc.code != "already_received":
            from rest_framework.exceptions import APIException
            error = APIException(exc.detail)
            error.status_code = exc.status
            raise error from exc
    return result
