"""The student projection contains only the deliberately published snapshot."""

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from academy.application.use_cases.student_video_access_context import (
    StudentVideoAccessError, ensure_student_video_watch_allowed, resolve_student_video_access_context,
)
from apps.core.permissions import IsStudent, TenantResolvedAndStaff
from apps.domains.video.models import AccessMode, LessonCaptions
from apps.domains.video.services.lesson_captions import change, read, source_for

from .playback_mixin import VideoPlaybackMixin


class CaptionCue(serializers.Serializer):
    start = serializers.IntegerField(min_value=0)
    end = serializers.IntegerField(min_value=1)
    text = serializers.CharField(max_length=500)
    chapter = serializers.CharField(max_length=80, allow_blank=True, default="")
    question = serializers.IntegerField(min_value=1, max_value=999, allow_null=True, default=None)


class LessonCaptionEditor(serializers.Serializer):
    version = serializers.CharField()
    duration = serializers.IntegerField()
    media_changed = serializers.BooleanField()
    review_limited = serializers.BooleanField()
    state = serializers.CharField()
    failure = serializers.CharField(allow_blank=True)
    proposal = CaptionCue(many=True)
    draft = CaptionCue(many=True)
    published = serializers.BooleanField()
    published_matches = serializers.BooleanField()


class CaptionEdit(serializers.Serializer):
    action = serializers.ChoiceField(choices=("generate", "save", "publish", "withdraw"))
    expected_version = serializers.RegexField(r"\A[a-f0-9]{64}\Z")
    cues = CaptionCue(many=True, required=False, allow_empty=False, max_length=6000)
    confirmed = serializers.BooleanField(default=False)

    def validate(self, data):
        if (data["action"] == "save") != ("cues" in data):
            raise serializers.ValidationError("초안 저장 시에만 전체 자막을 입력해 주세요.")
        if data["action"] in ("generate", "publish") and not data["confirmed"]:
            raise serializers.ValidationError("처리할 영상 또는 공개할 자막을 확인해 주세요.")
        return data


class CaptionReader(serializers.Serializer):
    cues = CaptionCue(many=True)


def _private(data):
    return Response(data, headers={"Cache-Control": "private, no-store"})


class LessonCaptionView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=LessonCaptionEditor)
    def get(self, request, video_id):
        return _private(read(request.tenant, video_id))

    @extend_schema(request=CaptionEdit, responses=LessonCaptionEditor)
    def put(self, request, video_id):
        form = CaptionEdit(data=request.data)
        form.is_valid(raise_exception=True)
        return _private(change(request.tenant, video_id, request.user, form.validated_data))


class StudentCaptionView(VideoPlaybackMixin, APIView):
    permission_classes = [IsAuthenticated, IsStudent]

    @extend_schema(parameters=[OpenApiParameter("enrollment_id", int, required=True)], responses=CaptionReader)
    def get(self, request, video_id):
        if getattr(request, "student_support_session", None) is not None:
            raise NotFound()
        eid = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(
            request.query_params.get("enrollment_id"),
        )
        video, _, media = source_for(request.tenant, video_id)
        try:
            context = resolve_student_video_access_context(
                request, video, explicit_enrollment_id=eid, allow_public_enrollment_write=False,
            )
            ensure_student_video_watch_allowed(context)
        except StudentVideoAccessError as exc:
            raise NotFound() from exc
        enrollment = context.enrollment
        if (not enrollment or enrollment.pk != eid or enrollment.tenant_id != request.tenant.pk
                or enrollment.status != "ACTIVE" or enrollment.student.user_id != request.user.pk
                or enrollment.lecture_id != video.session.lecture_id):
            raise NotFound()
        if (video.review_watch_limit_enabled or context.access_mode != AccessMode.FREE_REVIEW
                or not self._check_access(video=video, enrollment=enrollment)[0]):
            return _private({"cues": []})
        policy = self._effective_policy(
            video=video, enrollment=enrollment, perm=self._load_permission(video=video, enrollment=enrollment),
        )
        if not policy.get("allow_seek") or (policy.get("seek") or {}).get("mode", "free") != "free":
            return _private({"cues": []})
        cues = LessonCaptions.objects.filter(video=video, media_identity=media).values_list("published", flat=True).first()
        return _private({"cues": cues or []})
