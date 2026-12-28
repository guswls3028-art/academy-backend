"""Review and post one plain-text notice to an explicit class or lesson."""
import html
import uuid

from django.core import signing
from django.db import transaction
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import OpsAuditLog, TenantMembership
from apps.core.permissions import TenantResolvedAndStaff
from apps.core.services.learning_features import learning_features_enabled
from apps.core.services.tenant_access import STAFF_ROLES
from apps.domains.teacher_app.models import TeacherOpsExecution
from apps.support.teacher_app.notice_dependencies import (
    CommunityService, CommunityUserBlock, Lecture, PostMapping, ScopeNode, Session,
    ensure_scope_node_for_lecture, ensure_scope_node_for_session, sanitize_html,
)

from .service import proposal_digest

SALT = "teacher-app.notice.v1"
REVIEW_SECONDS = 1800


class NoticeInput(serializers.Serializer):
    lecture_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    # Omission must never broaden a lesson-specific request into a course-wide one.
    session_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, allow_null=True, required=True)
    title = serializers.CharField(max_length=120)
    content = serializers.CharField(max_length=3000)

    def validate(self, attrs):
        for key in ("lecture_id", "session_id"):
            value = self.initial_data[key]
            if value is not None and type(value) is not int:
                raise ValidationError({"detail": "강의와 차시를 다시 선택해 주세요."})
        if set(self.initial_data) != set(self.fields):
            raise ValidationError({"detail": "공지 내용과 대상을 다시 확인해 주세요."})
        return attrs


class Confirmation(serializers.Serializer):
    token = serializers.CharField(max_length=65536)


def _resolve(tenant, data, *, lock):
    lectures = Lecture.objects.filter(tenant=tenant, is_active=True, is_system=False)
    sessions = Session.objects.filter(lecture_id=data["lecture_id"])
    if lock:
        lectures = lectures.select_for_update()
        sessions = sessions.select_for_update()
    lecture = lectures.filter(pk=data["lecture_id"]).first()
    # Older public-video containers may not have been promoted to is_system yet.
    if not lecture or any("".join((field or "").split()) == "전체공개영상"
                          for field in (lecture.title, lecture.name)):
        raise NotFound("강의를 다시 선택해 주세요.")
    lesson = None
    if data["session_id"] is not None:
        lesson = sessions.filter(pk=data["session_id"]).first()
        if not lesson:
            raise NotFound("선택한 강의의 차시를 다시 확인해 주세요.")
    target = {
        "lecture_title": lecture.title, "session_title": lesson.title if lesson else None,
        "order": lesson.order if lesson else None,
        "date": str(lesson.date) if lesson and lesson.date else None,
        "section": lesson.section_id if lesson else None,
    }
    return lecture, lesson, target


def _check_community_access(tenant, actor):
    if CommunityUserBlock.objects.filter(tenant=tenant, user=actor).exists():
        raise PermissionDenied({"detail": "학원 운영진에 의해 커뮤니티 활동이 제한되었습니다.", "code": "user_blocked"})


class NoticeBase(APIView):
    permission_classes = (IsAuthenticated, TenantResolvedAndStaff)
    parser_classes = (JSONParser,)

    def check_permissions(self, request):
        super().check_permissions(request)
        if not learning_features_enabled(request.tenant):
            raise NotFound()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class NoticePreview(NoticeBase):
    @extend_schema(request=NoticeInput, responses=OpenApiTypes.OBJECT, tags=["teacher-app"])
    def post(self, request):
        _check_community_access(request.tenant, request.user)
        serializer = NoticeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _, _, target = _resolve(request.tenant, data, lock=False)
        payload = {
            "tenant": request.tenant.pk, "actor": request.user.pk, "nonce": str(uuid.uuid4()),
            "data": data, "target": target,
        }
        return Response({**data, **target, "token": signing.dumps(payload, salt=SALT, compress=True)})


def _publish(tenant, actor, payload):
    data = payload["data"]
    lecture, lesson, target = _resolve(tenant, data, lock=True)
    if target != payload["target"]:
        raise ValidationError({"detail": "게시 대상이 변경됐어요. 다시 확인해 주세요."})
    node = ensure_scope_node_for_session(lesson) if lesson else ensure_scope_node_for_lecture(lecture)
    audience = ScopeNode.objects.select_for_update().filter(
        tenant=tenant, pk=node.pk, lecture=lecture, session=lesson,
        level=ScopeNode.Level.SESSION if lesson else ScopeNode.Level.COURSE,
    ).first()
    if not audience:
        raise ValidationError({"detail": "게시 대상을 확인할 수 없어요. 강의와 차시를 다시 선택해 주세요."})
    staff = getattr(actor, "staff", None) or getattr(actor, "staff_profile", None)
    name = staff.name if staff and getattr(staff, "tenant_id", None) == tenant.pk else actor.get_full_name()
    content = sanitize_html("<br>".join(html.escape(line) for line in data["content"].splitlines()))
    post = CommunityService(tenant).create_post({
        "post_type": "notice", "status": "published", "title": data["title"], "content": content,
        "author_role": "staff", "author_display_name": name or None,
    }, [audience.pk])
    if list(PostMapping.objects.filter(post=post).values_list("node_id", flat=True)) != [audience.pk]:
        raise ValidationError({"detail": "공지 대상이 일치하지 않아 게시하지 않았어요."})
    return post


class NoticeConfirm(NoticeBase):
    @extend_schema(request=Confirmation, responses=OpenApiTypes.OBJECT, tags=["teacher-app"])
    @transaction.atomic
    def post(self, request):
        serializer = Confirmation(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        try:
            payload = signing.loads(token, salt=SALT, max_age=REVIEW_SECONDS)
        except signing.BadSignature:
            raise ValidationError({"detail": "미리보기가 만료되었거나 올바르지 않아요. 게시 목록을 확인해 주세요."}) from None
        tenant, actor = request.tenant, request.user
        if (payload["tenant"] != tenant.pk or payload["actor"] != actor.pk
                or not TenantMembership.objects.select_for_update().filter(
                    tenant=tenant, user=actor, is_active=True, role__in=STAFF_ROLES,
                ).exists()):
            raise PermissionDenied()
        _check_community_access(tenant, actor)
        digest = proposal_digest(payload)
        receipt, created = TeacherOpsExecution.objects.select_for_update().get_or_create(
            id=payload["nonce"],
            defaults={"tenant": tenant, "actor_user": actor, "proposal_digest": digest},
        )
        if not created:
            if (receipt.tenant_id != tenant.pk or receipt.actor_user_id != actor.pk
                    or receipt.proposal_digest != digest or receipt.status != TeacherOpsExecution.Status.SUCCEEDED
                    or receipt.result.get("kind") != "notice"):
                raise PermissionDenied()
            return Response({"post_id": receipt.result["post_id"], "replayed": True})
        post = _publish(tenant, actor, payload)
        receipt.result = {"kind": "notice", "post_id": post.pk}
        receipt.status = TeacherOpsExecution.Status.SUCCEEDED
        receipt.completed_at = timezone.now()
        receipt.save(update_fields=["result", "status", "completed_at", "updated_at"])
        OpsAuditLog.objects.create(
            actor_user=actor, target_tenant=tenant, action="teacher.assistant.notice",
            payload={"execution_id": str(receipt.pk), "post_id": post.pk,
                     "lecture_id": payload["data"]["lecture_id"], "session_id": payload["data"]["session_id"]},
        )
        return Response({"post_id": post.pk, "replayed": False})
