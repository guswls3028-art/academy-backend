from django.db import transaction
from django.http import FileResponse
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff
from apps.domains.community.models import CommunityUserBlock
from apps.domains.community.services.resource_files import OPACITIES, prepare_open
from apps.domains.community.services.resource_library import (
    RESOURCE_TYPES, get_resource, library_page, mark_read, reader_identity,
)
from apps.domains.community.services.resource_settings import (
    activity, change_folder, directory, get_settings, update_settings,
)

from ._common import sanitize_filename


class ResourceId(serializers.IntegerField):
    def __init__(self, **kwargs):
        super().__init__(min_value=1, max_value=2**63 - 1, **kwargs)


class ResourceFolderName(serializers.Serializer):
    name = serializers.CharField(max_length=60)


class ResourceRename(ResourceFolderName):
    expected_version = serializers.CharField(max_length=64)


class ResourceFolderItem(ResourceFolderName):
    id = ResourceId()


class ResourceManagedFolder(ResourceFolderItem):
    post_count = serializers.IntegerField()


class ResourceDirectory(serializers.Serializer):
    version = serializers.CharField()
    items = ResourceManagedFolder(many=True)


class ResourceLevel(serializers.Serializer):
    id = ResourceId()
    watermark = serializers.ChoiceField(choices=["off", *OPACITIES])


class ResourceFileSettings(ResourceLevel):
    original_name = serializers.CharField()
    can_preview = serializers.BooleanField()
    can_watermark = serializers.BooleanField()


class ResourceSettings(serializers.Serializer):
    draft = serializers.BooleanField()
    version = serializers.CharField()
    folder_id = ResourceId(allow_null=True)
    attachments = ResourceFileSettings(many=True)


class ResourceSettingsWrite(serializers.Serializer):
    publish = serializers.BooleanField(required=False)
    expected_version = serializers.CharField(max_length=64)
    folder_id = ResourceId(allow_null=True, required=False)
    attachments = ResourceLevel(many=True, max_length=10, allow_empty=False, required=False)

    def validate(self, attrs):
        if "publish" in attrs:
            if self.initial_data.get("publish") is not True or "folder_id" in attrs or "attachments" in attrs:
                raise serializers.ValidationError("현재 초안의 설정을 확인한 뒤 따로 게시해 주세요.")
            return attrs
        if not {"folder_id", "attachments"}.intersection(attrs):
            raise serializers.ValidationError("바꿀 폴더 또는 첨부 설정을 지정해 주세요.")
        return attrs


class ResourceQuery(serializers.Serializer):
    post_type = serializers.ChoiceField(choices=RESOURCE_TYPES, required=False)
    lecture_id = ResourceId(required=False)
    folder_id = ResourceId(required=False)
    unread = serializers.BooleanField(required=False, default=False)
    q = serializers.CharField(max_length=100, required=False, allow_blank=True)
    page = serializers.IntegerField(default=1, min_value=1, max_value=1000000)
    page_size = serializers.IntegerField(default=30, min_value=1, max_value=100)


class ResourceLecture(serializers.Serializer):
    id = ResourceId()
    title = serializers.CharField()


class ResourceScope(serializers.Serializer):
    lecture_id = ResourceId()
    lecture_title = serializers.CharField()
    session_id = ResourceId(allow_null=True)
    session_title = serializers.CharField(allow_null=True)


class CommunityLibraryAttachmentSerializer(serializers.Serializer):
    id = ResourceId()
    original_name = serializers.CharField()
    content_type = serializers.CharField()
    size_bytes = serializers.IntegerField()
    can_preview = serializers.BooleanField()
    unread = serializers.BooleanField()


class ResourceEntry(serializers.Serializer):
    post_id = ResourceId()
    post_type = serializers.CharField()
    title = serializers.CharField()
    created_at = serializers.DateTimeField()
    folder_id = ResourceId(allow_null=True)
    scopes = ResourceScope(many=True)
    unread = serializers.BooleanField()
    attachments = CommunityLibraryAttachmentSerializer(many=True)


class ResourcePage(serializers.Serializer):
    count = serializers.IntegerField()
    unread_count = serializers.IntegerField()
    folders = ResourceFolderItem(many=True)
    lectures = ResourceLecture(many=True)
    results = ResourceEntry(many=True)


class ResourceReadResult(serializers.Serializer):
    read_at = serializers.DateTimeField()


class ResourceAction(serializers.Serializer):
    action = serializers.ChoiceField(choices=("preview", "download"))


class ResourceActivityRow(serializers.Serializer):
    student_id = ResourceId()
    student_name = serializers.CharField()
    actor_role = serializers.CharField()
    preview_count = serializers.IntegerField()
    download_count = serializers.IntegerField()
    last_preview_at = serializers.DateTimeField(allow_null=True)
    last_download_at = serializers.DateTimeField(allow_null=True)
    last_at = serializers.DateTimeField()
    unusual = serializers.BooleanField()
    watermark_code = serializers.CharField(allow_null=True)


class ResourceActivity(serializers.Serializer):
    items = ResourceActivityRow(many=True)


def _validated(serializer, data):
    obj = serializer(data=data)
    obj.is_valid(raise_exception=True)
    return obj.validated_data


class ResourceView(APIView):
    permission_classes = [TenantResolvedAndStaff]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class ResourceManageView(ResourceView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and CommunityUserBlock.objects.filter(
            tenant=request.tenant, user=request.user,
        ).exists():
            raise PermissionDenied("학원 운영진에 의해 커뮤니티 활동이 제한되었습니다.")


class ResourceFolderView(ResourceManageView):
    @extend_schema(responses=ResourceDirectory)
    def get(self, request):
        return Response(directory(request.tenant))

    @extend_schema(request=ResourceFolderName, responses={201: ResourceDirectory})
    def post(self, request):
        return Response(change_folder(request.tenant, **_validated(ResourceFolderName, request.data)), status=201)


class ResourceFolderDetailView(ResourceManageView):
    @extend_schema(request=ResourceRename, responses=ResourceDirectory)
    def patch(self, request, folder_id):
        data = _validated(ResourceRename, request.data)
        return Response(change_folder(request.tenant, folder_id=folder_id, **data))

    @extend_schema(parameters=[OpenApiParameter("expected_version", str, required=True)], responses=ResourceDirectory)
    def delete(self, request, folder_id):
        return Response(change_folder(
            request.tenant, folder_id=folder_id, expected_version=request.query_params.get("expected_version"),
        ))


class ResourceSettingsView(ResourceManageView):
    @extend_schema(responses=ResourceSettings)
    def get(self, request, post_id):
        return Response(get_settings(request.tenant, post_id))

    @extend_schema(request=ResourceSettingsWrite, responses=ResourceSettings)
    def put(self, request, post_id):
        return Response(update_settings(request.tenant, post_id, _validated(ResourceSettingsWrite, request.data)))


class ResourceActivityView(ResourceView):
    @extend_schema(responses=ResourceActivity)
    def get(self, request, post_id, att_id):
        return Response(activity(request.tenant, post_id, att_id))


class ResourceLibraryView(ResourceView):
    permission_classes = [TenantResolvedAndMember]

    @extend_schema(parameters=[ResourceQuery], responses=ResourcePage)
    def get(self, request):
        return Response(library_page(request, _validated(ResourceQuery, request.query_params)))


class ResourceReadView(ResourceView):
    permission_classes = [TenantResolvedAndMember]

    @extend_schema(request=None, responses=ResourceReadResult)
    @transaction.atomic
    def post(self, request, post_id):
        identity = reader_identity(request, lock=True)
        post = get_resource(request.tenant, post_id, identity, lock=True)
        return Response(mark_read(post, identity, timezone.now()))


class ResourceOpenView(ResourceView):
    permission_classes = [TenantResolvedAndMember]

    @extend_schema(request=ResourceAction, responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def post(self, request, post_id, att_id):
        action = _validated(ResourceAction, request.data)["action"]
        stream, media, filename = prepare_open(request, post_id, att_id, action)
        response = FileResponse(
            stream, content_type=media, as_attachment=action == "download", filename=sanitize_filename(filename),
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "sandbox"
        return response
