"""Check the account again before attaching the uploaded file to its student and exam."""

import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.domains.results.models import SchoolReportPhoto
from apps.support.inventory.student_dependencies import student_storage_namespace_has_legacy_conflict
from apps.support.results.parent_comment_dependencies import get_request_student, is_request_parent
from apps.support.results.report_photos import active_photos, schedule_ocr
from apps.support.results.school_reports import SchoolReportTermSerializer, _term_scores
from apps.support.students.namespace_lock import lock_student_creation_tenant_reference

INVALID_ACCOUNT = "학원과 제출할 학생을 다시 확인해 주세요."
MAX_BYTES = 20 * 1024 * 1024


def authenticated_scope(request, *, lock=False):
    if not request.tenant or not request.tenant.is_active:
        raise NotFound(INVALID_ACCOUNT)
    if getattr(request, "student_support_session", None) is not None:
        raise PermissionDenied()
    student = get_request_student(request, for_update=lock)
    parent = is_request_parent(request)
    data = request.query_params if request.method == "GET" else request.data
    selected = data.get("selected_student_id")
    if (not student or (parent and str(selected) != str(student.pk))
            or (not parent and selected is not None)):
        raise PermissionDenied("제출할 학생을 다시 선택해 주세요.")

    body = SchoolReportTermSerializer(data=data)
    body.is_valid(raise_exception=True)
    term = body.term()
    if term.source != "school_exam":
        raise ValidationError({"detail": "내신 성적표만 사진으로 제출할 수 있습니다."})
    return student, term


def is_received(tenant, student, term):
    return bool(
        active_photos(tenant, term).filter(student=student).exists()
        or _term_scores(tenant, term).filter(student=student, direct_entry=False).exists()
    )


def receipt(term, received):
    label = "기말고사" if term.exam_round == "second" else "중간고사"
    return {
        "exam_label": f"{term.academic_year}학년도 {term.semester}학기 {label}",
        "status": "submitted" if received else "ready",
    }


def photo_status(request):
    student, term = authenticated_scope(request)
    return receipt(term, is_received(request.tenant, student, term))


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


def submit(request):
    from apps.domains.inventory.r2_path import build_r2_key, safe_filename
    from apps.domains.inventory.views import _attach_inventory_upload, _persist_inventory_upload, _InventoryUploadFailure

    tenant = request.tenant
    student, term = authenticated_scope(request)
    result = receipt(term, True)
    if is_received(tenant, student, term):
        return result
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
            owner, current = authenticated_scope(request, lock=True)
        except (NotFound, PermissionDenied) as exc:
            raise _InventoryUploadFailure(status=403, detail=INVALID_ACCOUNT) from exc
        if (owner.pk != student.pk or owner.ps_number != student.ps_number or current != term
                or student_storage_namespace_has_legacy_conflict(
                    tenant_id=tenant.pk, student_id=owner.pk, ps_number=owner.ps_number,
                )):
            raise _InventoryUploadFailure(status=409, detail="학생 정보가 변경되었습니다. 다시 확인해 주세요.")
        if is_received(tenant, owner, term):
            raise _InventoryUploadFailure(status=409, detail="이미 접수한 성적표입니다.", code="already_received")
        inventory, rows = _attach_inventory_upload(**kwargs)
        origin = "parent" if is_request_parent(request) else "student"
        photo = SchoolReportPhoto.objects.create(
            tenant=tenant, student=owner, origin=origin, evidence_file=inventory, **term.as_dict(),
        )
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
