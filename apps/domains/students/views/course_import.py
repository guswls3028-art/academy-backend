from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import action

from apps.domains.students.serializers import StudentBulkCreateSerializer, StudentExcelUploadAcceptedSerializer


class CoursePreviewSerializer(serializers.Serializer):
    lecture = serializers.IntegerField(min_value=1)
    file = serializers.FileField()
    worksheet_name = serializers.CharField(required=False, trim_whitespace=False, max_length=31)


class CourseConfirmSerializer(StudentBulkCreateSerializer, CoursePreviewSerializer):
    students = None
    initial_password_mode = None
    preview_job_id = serializers.UUIDField()
    student_notice = serializers.ChoiceField(choices=("auto", "skip"))
    parent_notice = serializers.ChoiceField(choices=("auto", "skip"))

    def validate(self, attrs):
        # A sheet of existing students requires no student or parent credentials.
        for prefix in ("", "parent_"):
            mode = attrs.get("password_mode" if not prefix else "parent_initial_password_mode")
            if attrs.get(prefix + "initial_password") and mode not in (None, "fixed"):
                raise serializers.ValidationError({"detail": "직접 입력한 비밀번호와 선택한 방식이 일치하지 않습니다."})
        return attrs


class CourseImportActions:
    def _course_job(self, request, serializer_type, *, confirm):
        from apps.support.students.course_upload import submit_course_import

        form = serializer_type(data=request.data, context={"request": request})
        form.is_valid(raise_exception=True)
        return submit_course_import(request, form.validated_data, confirm=confirm)

    @extend_schema(request=CoursePreviewSerializer, responses={202: StudentExcelUploadAcceptedSerializer})
    @action(detail=False, methods=["post"], url_path="course-import-preview")
    def course_import_preview(self, request):
        """선택한 강의의 엑셀 명단을 변경 없이 검토합니다."""
        return self._course_job(request, CoursePreviewSerializer, confirm=False)

    @extend_schema(request=CourseConfirmSerializer, responses={202: StudentExcelUploadAcceptedSerializer})
    @action(detail=False, methods=["post"], url_path="course-import-confirm")
    def course_import_confirm(self, request):
        """같은 파일과 검토 결과를 확인해 신규 학생과 강의 수강을 함께 등록합니다."""
        return self._course_job(request, CourseConfirmSerializer, confirm=True)
