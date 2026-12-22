# apps/domains/results/serializers/wrong_note_pdf_serializers.py
from __future__ import annotations

from rest_framework import serializers


class WrongNotePDFStatusSerializer(serializers.Serializer):
    """
    오답노트 PDF Job 상태 조회 응답

    ✅ 프론트 폴링용 최소 필드
    - status: PENDING/RUNNING/DONE/FAILED
    - file_url: DONE일 때 다운로드 URL
    - error_message: FAILED일 때 표시
    """
    job_id = serializers.IntegerField()
    status = serializers.CharField()
    file_path = serializers.CharField(allow_blank=True)
    file_url = serializers.CharField(allow_blank=True, allow_null=True)
    error_message = serializers.CharField(allow_blank=True)
    output_format = serializers.CharField()
    filename = serializers.CharField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class WrongNoteDocumentOptions(serializers.Serializer):
    template_id = serializers.IntegerField(required=False, min_value=1)
    layout = serializers.ChoiceField(required=False, choices=("journal", "compact"))
    prompt = serializers.CharField(required=False, allow_blank=True, max_length=60)
    title = serializers.CharField(required=False, allow_blank=True, max_length=80)
    accent = serializers.RegexField(r"^#[0-9a-fA-F]{6}$", required=False)
    writing_space_mm = serializers.IntegerField(required=False, min_value=0, max_value=60)

    def to_internal_value(self, data):
        from apps.domains.results.services.wrong_note_document_options import normalize_options

        try:
            return normalize_options(data) or {}
        except ValueError as exc:
            raise serializers.ValidationError({"non_field_errors": [str(exc)]}) from exc


def request_document_options(request):
    """Missing options must not add any tenant lookup to the existing request."""
    raw = request.data.get("document_options")
    if raw is None:
        return None
    form = WrongNoteDocumentOptions(data=raw)
    if not form.is_valid():
        raise serializers.ValidationError({"document_options": form.errors})
    return authorized_document_options(
        request.tenant, form.validated_data, output_format=str(request.data.get("output_format") or "pdf").lower(),
    )


def authorized_document_options(tenant, options, *, output_format="pdf"):
    if not options:
        return None
    from apps.core.services.learning_features import learning_features_enabled
    from rest_framework.exceptions import PermissionDenied

    if not learning_features_enabled(tenant):
        raise PermissionDenied("이 학원에서는 맞춤 오답노트 양식을 사용할 수 없습니다.")
    if options.get("template_id"):
        from apps.domains.results.models import WrongNoteTemplate
        if not WrongNoteTemplate.objects.filter(
            tenant=tenant, pk=options["template_id"], archived_at__isnull=True, kind=output_format,
        ).exists():
            raise serializers.ValidationError({"detail": "양식이 없거나 출력 형식이 다릅니다. 학원 양식을 다시 선택하세요."})
    return options


class WrongNoteDocumentRequest(serializers.Serializer):
    enrollment_id = serializers.IntegerField(required=False, min_value=1)
    student_id = serializers.IntegerField(required=False, min_value=1)
    lecture_id = serializers.IntegerField(required=False, min_value=1)
    exam_id = serializers.IntegerField(required=False, min_value=1)
    from_session_order = serializers.IntegerField(required=False, min_value=1)
    to_session_order = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    source_selection = serializers.ListField(child=serializers.DictField(), required=False)
    source_fingerprint = serializers.CharField(required=False)
    output_format = serializers.RegexField(r"^(pdf|hwpx)$", required=False)
    document_options = WrongNoteDocumentOptions(required=False, allow_null=True)


class WrongNoteDocumentCreated(serializers.Serializer):
    job_id = serializers.IntegerField()
    status = serializers.CharField()
    status_url = serializers.URLField()
    output_format = serializers.CharField()
    source_fingerprint = serializers.CharField()
