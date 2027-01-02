import hashlib
import logging
import re
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from apps.core.services.jsw_academy import jsw_enabled
from apps.domains.community.services.html_sanitizer import sanitize_html
from apps.domains.community.services.deletion import (
    CommunityDeleteScopeError,
    delete_post_content,
    delete_reply_content,
    deletion_result,
)
from django.db.models import Exists, OuterRef, Q
from rest_framework import serializers, viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser

from apps.api.common.query_params import parse_query_bool, parse_query_int

from apps.domains.community.api.serializers import (
    PostEntitySerializer,
    PostReplySerializer,
    PostAttachmentSerializer,
)
from apps.domains.community.selectors import (
    get_posts_for_node,
    get_post_by_id,
    get_all_posts_for_tenant,
    get_empty_post_queryset,
    get_posts_by_type_for_tenant,
    get_post_counts_by_node,
)
from apps.domains.community.services import CommunityService, qna_trash
from apps.domains.community.services.qna_assignments import QnaRouting, create_routed_question
from apps.domains.community.models import PostEntity, PostReply, PostAttachment, PostLike, PostReplyLike, CommunityReport, CommunityUserBlock, CommunityNotification
from apps.core.permissions import TenantResolvedAndMember
from apps.core.parsing import parse_bool
from apps.core.services.tenant_access import get_authorized_tenant_role, user_has_active_staff_access
from apps.support.community.post_dependencies import (
    dispatch_qna_matchup_search,
    get_reply_event_notifier,
    get_request_student,
    get_request_student_for_write,
    student_activity_rank,
    visible_scope_node_ids_for_students,
)
from apps.support.community.storage_cleanup_dependencies import lock_storage_object_keys

from ._common import (
    _get_tenant_from_request,
    MAX_ATTACHMENT_SIZE,
    MAX_ATTACHMENTS_PER_POST,
    is_attachment_allowed,
    normalize_idempotency_key,
    sanitize_filename,
)

from ._reply_images import create_qna_reply, plan_reply_images, reply_image_prefix
from .qna_assignments import (
    QNA_PARAMS, CommunityPostCreateSerializer, CommunityPostReadSerializer, StaffCommunityPageSerializer,
)

logger = logging.getLogger(__name__)


def _parse_node_ids(data, *, required=False):
    if not isinstance(data, dict) or (required and "node_ids" not in data):
        raise ValidationError({"detail": "node_ids must be provided as a list"})
    values = data.get("node_ids", [])
    if not isinstance(values, list):
        raise ValidationError({"detail": "node_ids must be a list"})
    node_ids = []
    for value in values:
        if isinstance(value, str):
            value = value.strip()
            if value.isascii() and value.isdecimal() and len(value) <= 19:
                value = int(value)
        if type(value) is not int or not 0 < value <= 9223372036854775807:
            raise ValidationError({"detail": "node_ids must be positive integers"})
        node_ids.append(value)
    return node_ids


class PostViewSet(viewsets.ModelViewSet):
    """Post CRUD. tenant from request. list: ?node_id= or admin list."""
    serializer_class = PostEntitySerializer
    permission_classes = [TenantResolvedAndMember]
    STUDENT_WRITABLE_POST_TYPES = {"board", "qna", "counsel"}
    STUDENT_UPDATE_FIELDS = {"title", "content", "category_label"}

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Apply the existing block to every content/reaction addition and
        # edit. Reads and authorized removal keep their existing behavior.
        if request.method in {"POST", "PUT", "PATCH"} and self._is_user_blocked(request):
            raise PermissionDenied({
                "detail": "학원 운영진에 의해 커뮤니티 활동이 제한되었습니다.",
                "code": "user_blocked",
            })

    def update(self, request, *args, **kwargs):
        """학생/학부모는 현재 학생 컨텍스트의 본인 글만 수정 가능."""
        instance = self.get_object()
        is_parent = getattr(request.user, "parent_profile", None) is not None
        if is_parent and instance.post_type not in {"qna", "counsel"}:
            return self._parent_read_only_response("글 수정")
        request_student = (
            get_request_student_for_write(request)
            if is_parent
            else get_request_student(request)
        )
        if request_student is not None and getattr(instance, "created_by_id", None) != request_student.id:
            return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    @extend_schema(parameters=[
        OpenApiParameter("expected_reply_version", str, description="질문을 삭제하기 전 확인한 답변 번호(예시 ids:3,9)"),
    ])
    def destroy(self, request, *args, **kwargs):
        """학생/학부모는 현재 학생 컨텍스트의 본인 글만 삭제 가능."""
        try:
            with transaction.atomic():
                instance = self.get_object()
                instance = get_object_or_404(
                    PostEntity.objects.select_for_update(), pk=instance.pk, tenant=request.tenant,
                )
                is_parent = getattr(request.user, "parent_profile", None) is not None
                if is_parent and instance.post_type not in {"qna", "counsel"}:
                    return self._parent_read_only_response("글 삭제")
                request_student = (
                    get_request_student_for_write(request)
                    if is_parent
                    else get_request_student(request)
                )
                if request_student is not None and instance.created_by_id != request_student.id:
                    return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)
                from apps.domains.community.models import support_kind_for_post
                if support_kind_for_post(instance):
                    return Response(
                        {"detail": "지원 문의 기록은 제출 후 삭제할 수 없습니다."},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                if instance.post_type == "qna":
                    qna_trash.move_to_trash(request, instance)
                    return Response(status=status.HTTP_204_NO_CONTENT)
                deleted, intent_ids = delete_post_content(post=instance)
        except CommunityDeleteScopeError:
            return self._delete_scope_mismatch_response()
        return self._content_deleted_response(request.tenant.id, deleted, intent_ids)

    @extend_schema(
        parameters=[OpenApiParameter("page", int), OpenApiParameter("page_size", int)],
        responses=inline_serializer(name="QnaTrashPage", fields={
            "count": serializers.IntegerField(),
            "results": inline_serializer(name="QnaTrashItem", many=True, fields={
                "id": serializers.IntegerField(), "kind": serializers.CharField(help_text="question 또는 reply"),
                "post_id": serializers.IntegerField(), "reply_id": serializers.IntegerField(allow_null=True),
                "title": serializers.CharField(), "preview": serializers.CharField(allow_blank=True),
                "deleted_at": serializers.DateTimeField(), "attachment_count": serializers.IntegerField(),
                "reply_count": serializers.IntegerField(),
            }),
        }),
    )
    @action(detail=False, methods=["get"], url_path="qna-trash")
    def list_qna_trash(self, request):
        page = parse_query_int(request.query_params, "page", default=1, min_value=1, max_value=1000000)
        size = parse_query_int(request.query_params, "page_size", default=20, min_value=1, max_value=100)
        return Response(qna_trash.list_trash(request, page, size))

    @extend_schema(request=None, parameters=[
        OpenApiParameter("entry_id", int, location=OpenApiParameter.PATH),
    ], responses=inline_serializer(name="QnaRestored", fields={
        "post_id": serializers.IntegerField(), "reply_id": serializers.IntegerField(allow_null=True),
    }))
    @action(detail=False, methods=["post"], url_path=r"qna-trash/(?P<entry_id>[0-9]{1,19})/restore")
    def restore_qna(self, request, entry_id=None):
        if not 0 < int(entry_id) < 2**63:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(qna_trash.restore(request, int(entry_id)))

    @staticmethod
    def _delete_scope_mismatch_response():
        return Response(
            {"code": "storage_cleanup_scope_mismatch", "detail": "첨부파일의 저장 범위를 확인할 수 없어 삭제하지 않았습니다."},
            status=status.HTTP_409_CONFLICT,
        )

    @staticmethod
    def _content_deleted_response(tenant_id, deleted, intent_ids):
        result = deletion_result(tenant_id=tenant_id, deleted=deleted, intent_ids=intent_ids)
        if result.get("code") == "community_storage_cleanup_pending":
            return Response(result, status=status.HTTP_502_BAD_GATEWAY)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _is_user_blocked(self, request) -> bool:
        """사용자 커뮤니티 차단 check (#49 G2). 차단된 사용자는 write/reaction 차단."""
        tenant = getattr(request, "tenant", None)
        user = getattr(request, "user", None)
        if not tenant or not user or not getattr(user, "is_authenticated", False):
            return False
        return CommunityUserBlock.objects.filter(tenant=tenant, user=user).exists()

    @staticmethod
    def _parent_read_only_response(action_label: str = "커뮤니티 활동"):
        return Response(
            {"detail": f"학부모 계정은 {action_label}이 제한됩니다.", "code": "parent_read_only"},
            status=status.HTTP_403_FORBIDDEN,
        )

    def _limited_reader_student_ids(self, request) -> list[int]:
        """학생/학부모가 볼 수 있는 학생 id 목록. staff는 이 helper를 쓰지 않는다."""
        request_student = get_request_student(request)
        if request_student is not None:
            return [request_student.id]

        return []

    def _visible_node_ids_for_request(self, request) -> set[int]:
        tenant = getattr(request, "tenant", None)
        student_ids = self._limited_reader_student_ids(request)
        if not tenant or not student_ids:
            return set()

        return visible_scope_node_ids_for_students(
            tenant=tenant,
            student_ids=student_ids,
        )

    def _own_student_post_filter(self, request) -> Q:
        student_ids = self._limited_reader_student_ids(request)
        if not student_ids:
            return Q(pk__in=[])
        return Q(created_by_id__in=student_ids)

    def _post_visible_to_request(self, request, post) -> bool:
        """단건 가시성 SSOT — retrieve/replies/like/reply_like/reply_detail 공용.
        staff: 모두 OK. 학생/학부모: published & 공개 타입 & 수강 매핑 가시성.

        2026-05-11 보안 리뷰 결과: like/reply_like/replies/reply_detail에서 visibility 우회 가능했음.
        helper로 일관 적용해서 학생 권한 누출(student A → student B의 QnA reaction) 차단.
        """
        from apps.domains.community.models import support_kind_for_post

        if post.post_type == "qna" and post.created_by_id and post.created_by.tenant_id != request.tenant.pk:
            return False
        if support_kind_for_post(post):
            return self._is_staff_request(request)
        if self._is_staff_request(request):
            return True
        student_ids = self._limited_reader_student_ids(request)
        if post.post_type in ("notice", "materials"):
            from apps.domains.community.services.resource_library import visible_resources

            return bool(student_ids) and visible_resources(
                request.tenant, self._visible_node_ids_for_request(request),
            ).filter(pk=post.pk).exists()
        is_own = getattr(post, "created_by_id", None) in student_ids
        if is_own:
            return True
        if getattr(post, "status", "") != "published":
            return False
        from apps.domains.community.models.post import STUDENT_PUBLIC_POST_TYPES
        if getattr(post, "post_type", "") not in STUDENT_PUBLIC_POST_TYPES:
            return False

        mappings = list(getattr(post, "mappings", []).all()) if hasattr(getattr(post, "mappings", None), "all") else []
        if not mappings:
            return True

        visible_node_ids = self._visible_node_ids_for_request(request)
        if not visible_node_ids:
            return False
        return any(getattr(mapping, "node_id", None) in visible_node_ids for mapping in mappings)

    @extend_schema(responses=CommunityPostReadSerializer)
    def retrieve(self, request, *args, **kwargs):
        """단건 조회: 학생/학부모는 published 공개 타입 또는 본인 작성 글만 허용."""
        tenant = _get_tenant_from_request(request)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        pk = int(kwargs.get("pk", 0))
        post = get_post_by_id(tenant, pk)
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(post)
        response = serializer.data
        if post.post_type == "qna" and self._is_staff_request(request):
            routing = QnaRouting(tenant, request.user.pk)
            current = routing.scoped(PostEntity.objects.filter(tenant=tenant, pk=post.pk)).first()
            response["qna_assignment"] = routing.assignment(current) if current else None
        return Response(response)

    def _is_staff_request(self, request) -> bool:
        """staff/admin 여부를 TenantMembership 역할로 판단. 학부모는 staff가 아님."""
        return user_has_active_staff_access(
            request.user, getattr(request, "tenant", None),
        )

    def _can_manage_post_nodes(self, request) -> bool:
        return get_authorized_tenant_role(
            request.user, getattr(request, "tenant", None),
        ) in ("owner", "admin", "staff")

    def _with_is_liked(self, qs, request):
        user = getattr(request, "user", None)
        tenant = getattr(request, "tenant", None)
        if not user or not getattr(user, "is_authenticated", False) or not tenant:
            return qs
        return qs.annotate(
            is_liked_anno=Exists(
                PostLike.objects.filter(
                    tenant=tenant,
                    post_id=OuterRef("pk"),
                    user_id=user.id,
                )
            )
        )

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return get_empty_post_queryset()
        request_student = get_request_student(self.request)
        is_staff = self._is_staff_request(self.request)
        is_limited_reader = request_student is not None or getattr(self.request.user, "parent_profile", None) is not None
        raw = self.request.query_params.get("node_id")
        try:
            node_id = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            node_id = None
        if node_id is not None:
            if is_limited_reader and node_id not in self._visible_node_ids_for_request(self.request):
                return get_empty_post_queryset()
            qs = get_posts_for_node(tenant, node_id, include_inherited=True, include_unpublished=is_staff)
            if is_limited_reader:
                from apps.domains.community.models.post import STUDENT_PUBLIC_POST_TYPES
                public_filter = Q(post_type__in=STUDENT_PUBLIC_POST_TYPES) | self._own_student_post_filter(self.request)
                qs = qs.filter(public_filter)
        else:
            qs = get_all_posts_for_tenant(tenant, include_unpublished=is_staff)
            # 학생/학부모 요청 시 node_id 없으면 본인/자녀 작성 글만 반환 (학생 앱 "내 질문" 목록)
            if is_limited_reader:
                qs = qs.filter(self._own_student_post_filter(self.request))

        if not is_staff:
            from apps.domains.community.services.resource_library import restrict_resources

            qs = restrict_resources(qs, self.request, request_student)

        # The student detail overlay must never turn an invalid author filter
        # into an unfiltered tenant-wide history. Intersect with the caller's
        # existing visibility scope, including student/parent restrictions.
        if "author_student" in self.request.query_params:
            author_student_id = parse_query_int(
                self.request.query_params, "author_student",
                default=0, min_value=1, max_value=9223372036854775807,
            )
            qs = qs.filter(created_by_id=author_student_id, created_by__tenant=tenant).order_by("-created_at", "-id")

        # F4: post_type server-side filter
        from apps.domains.community.models.post import VALID_POST_TYPES
        post_type_param = (self.request.query_params.get("post_type") or "").strip().lower()
        if post_type_param:
            if post_type_param not in VALID_POST_TYPES:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({"post_type": f"허용되지 않는 타입입니다: {post_type_param}"})
            qs = qs.filter(post_type=post_type_param)

        q = (self.request.query_params.get("q") or "").strip()[:100]
        if q:
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(content__icontains=q)
                | Q(author_display_name__icontains=q)
                | Q(category_label__icontains=q)
            ).distinct()

        return self._with_is_liked(qs, self.request)

    @extend_schema(
        parameters=[*QNA_PARAMS, OpenApiParameter("qna_assignments", bool)],
        description="교직원 질문 목록은 담당 필터와 선택 집계를 지원합니다. 학생 본인 목록은 기존 배열 응답을 유지합니다.",
        responses=StaffCommunityPageSerializer,
    )
    def list(self, request, *args, **kwargs):
        # 학생 "내 질문" 목록: node_id 없이 호출 시 페이지네이션 없이 전체 반환 (학생 앱에서 한 번에 조회)
        request_student = get_request_student(request)
        assignment = request.query_params.get("qna_assignment")
        is_qna = (request.query_params.get("post_type") or "").strip().lower() == "qna"
        if assignment is not None and (not is_qna or assignment not in ("all", "mine", "unassigned")):
            raise ValidationError({"qna_assignment": "질문의 담당 필터를 확인해 주세요."})
        if is_qna and request_student is None and self._is_staff_request(request):
            routing = QnaRouting(request.tenant, request.user.pk)
            qs = self.filter_queryset(self.get_queryset()).filter(
                Q(created_by__isnull=True) | Q(created_by__tenant=request.tenant),
            )
            posts = routing.scoped(qs, assignment or "all")
            page = self.paginate_queryset(posts)
            rows = page if page is not None else posts
            data = self.get_serializer(rows, many=True).data
            for row, post in zip(data, rows):
                row["qna_assignment"] = routing.assignment(post)
            if page is None:
                return Response(data)
            response = self.get_paginated_response(data)
            if parse_query_bool(request.query_params, "qna_assignments", default=False):
                response.data.update(routing.pending())
            return response
        if assignment is not None:
            raise PermissionDenied()
        if request_student is not None and request.query_params.get("node_id") in (None, ""):
            qs = self.filter_queryset(self.get_queryset())
            serializer = self.get_serializer(qs, many=True)
            return Response(serializer.data)
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="notices")
    def notices(self, request):
        """GET /community/posts/notices/ — 공지 목록."""
        return self._list_by_type(request, "notice")

    def _list_by_type(self, request, post_type: str):
        """
        공용: post_type별 목록 (notices/board/materials 공통).
        학생 요청 시 가시성 정책 적용:
          - mapping 없음(전체글) → 보임
          - mapping 있음 → 학생이 수강 중인 강의/세션 node에 매핑된 것만 보임
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        qs = get_posts_by_type_for_tenant(tenant, post_type)

        # 학생이면 수강 기반 스코프 필터링
        request_student = get_request_student(request)
        is_limited_reader = (
            request_student is not None
            or getattr(request.user, "parent_profile", None) is not None
        )
        if post_type in ("notice", "materials") and not self._is_staff_request(request):
            from apps.domains.community.services.resource_library import restrict_resources

            qs = restrict_resources(qs, request, request_student)
        elif is_limited_reader:
            visible_node_ids = self._visible_node_ids_for_request(request)
            qs = qs.filter(
                Q(mappings__isnull=True) | Q(mappings__node_id__in=visible_node_ids)
            ).distinct()

        # 검색 q — 제목/내용 icontains. tenant scope는 이미 위에서 적용됨.
        # 2026-05-11 보안 리뷰 M2: frontend가 q 파라미터를 보내지만 server는 무시했음.
        q = (request.query_params.get("q") or "").strip()[:100]
        if q:
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(content__icontains=q)
                | Q(author_display_name__icontains=q)
                | Q(category_label__icontains=q)
            ).distinct()

        # 정렬 ordering — latest(default) / replies / likes
        # P3 follow-up: like_count_anno/replies_count는 _base_queryset 이미 annotate.
        ordering = (request.query_params.get("ordering") or "").strip().lower()
        if ordering == "likes":
            qs = qs.order_by("-like_count_anno", "-created_at")
        elif ordering == "replies":
            qs = qs.order_by("-replies_count", "-created_at")

        page_size = min(
            parse_query_int(
                request.query_params,
                "page_size",
                default=50,
                min_value=1,
            ),
            200,
        )
        page = parse_query_int(
            request.query_params,
            "page",
            default=1,
            min_value=1,
        )
        total = qs.count()
        offset = (page - 1) * page_size
        page_qs = self._with_is_liked(qs, request)[offset : offset + page_size]
        serializer = self.get_serializer(page_qs, many=True)
        return Response({
            "count": total,
            "results": serializer.data,
        })

    @action(detail=False, methods=["get"], url_path="board")
    def board(self, request):
        """GET /community/posts/board/ — 게시판 목록."""
        return self._list_by_type(request, "board")

    @action(detail=False, methods=["get"], url_path="materials")
    def materials(self, request):
        """GET /community/posts/materials/ — 자료실 목록."""
        return self._list_by_type(request, "materials")
    @action(detail=False, methods=["get"], url_path="my-activity")
    def my_activity(self, request):
        """GET /community/posts/my-activity/?days=30
        본인 활동 카운트 + 학생 ranking 등수(학생인 경우만). 학생/학부모/staff 모두 사용 가능.
        SSOT: AdminCommunityStatsView의 top_students 알고리즘 재사용.
        """
        from datetime import timedelta
        from django.utils import timezone
        from apps.domains.community.models import PostLike, PostReplyLike
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        days = max(
            1,
            min(
                parse_query_int(request.query_params, "days", default=30),
                365,
            ),
        )
        since = timezone.now() - timedelta(days=days)

        request_student = get_request_student(request)
        if request_student is None:
            # staff 본인: 본인 PostEntity(created_by=null이지만 author_display_name + author_role=staff) 카운트는 별도. 단순화: staff는 본인 활동 X.
            return Response({"is_student": False, "days": days, "post_count": 0, "reply_count": 0, "received_likes": 0, "rank": None, "total_active_students": 0})

        # 학생 본인 카운트
        post_count = PostEntity.objects.filter(tenant=tenant, created_by=request_student, created_at__gte=since).count()
        reply_count = PostReply.objects.filter(tenant=tenant, created_by=request_student, created_at__gte=since).count()
        # 받은 좋아요 (본인 글 + 댓글)
        received_post_likes = PostLike.objects.filter(tenant=tenant, post__created_by=request_student, created_at__gte=since).count()
        received_reply_likes = PostReplyLike.objects.filter(tenant=tenant, reply__created_by=request_student, created_at__gte=since).count()
        received_likes = received_post_likes + received_reply_likes

        # 누적 카운트 (전체 기간) — 배지 산정용 (#52)
        lifetime_post = PostEntity.objects.filter(tenant=tenant, created_by=request_student).count()
        lifetime_reply = PostReply.objects.filter(tenant=tenant, created_by=request_student).count()
        lifetime_received_likes = (
            PostLike.objects.filter(tenant=tenant, post__created_by=request_student).count()
            + PostReplyLike.objects.filter(tenant=tenant, reply__created_by=request_student).count()
        )
        # 배지 규칙 (단순 threshold)
        badges = []
        if lifetime_post >= 1: badges.append({"key": "first_post", "label": "✏️ 첫 글 작성"})
        if lifetime_post >= 10: badges.append({"key": "active_writer", "label": "🔥 활동 작가 (글 10+)"})
        if lifetime_post >= 50: badges.append({"key": "veteran_writer", "label": "📚 베테랑 (글 50+)"})
        if lifetime_reply >= 1: badges.append({"key": "first_reply", "label": "💬 첫 댓글"})
        if lifetime_reply >= 20: badges.append({"key": "helpful_commenter", "label": "🤝 적극 참여 (댓글 20+)"})
        if lifetime_received_likes >= 10: badges.append({"key": "loved", "label": "❤️ 사랑받는 (♥ 10+)"})
        if lifetime_received_likes >= 50: badges.append({"key": "popular", "label": "🌟 인기 (♥ 50+)"})

        # ranking — 본인 score + 본인보다 높은 점수 학생 수
        my_score = post_count + reply_count
        rank, total_active = student_activity_rank(
            tenant=tenant,
            since=since,
            my_score=my_score,
        )
        return Response({
            "is_student": True,
            "days": days,
            "post_count": post_count,
            "reply_count": reply_count,
            "received_likes": received_likes,
            "score": my_score,
            "rank": rank,
            "total_active_students": total_active,
            "lifetime": {
                "post_count": lifetime_post,
                "reply_count": lifetime_reply,
                "received_likes": lifetime_received_likes,
            },
            "badges": badges,
        })

    @action(detail=False, methods=["get"], url_path="counts")
    def counts(self, request):
        """GET /community/posts/counts/?post_type=notice — 트리 카운트 집계.

        프론트가 500건 풀 페치하지 않도록 노드/강의별 카운트만 단일 query로 반환.
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post_type = (request.query_params.get("post_type") or "").strip().lower()
        from apps.domains.community.models.post import STUDENT_PUBLIC_POST_TYPES, VALID_POST_TYPES
        if post_type not in VALID_POST_TYPES:
            return Response(
                {"detail": f"허용되지 않는 post_type입니다: {post_type}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        visible_node_ids = None
        if not self._is_staff_request(request):
            if post_type not in STUDENT_PUBLIC_POST_TYPES:
                return Response({
                    "total": 0,
                    "by_node_id": {},
                    "by_lecture_id": {},
                    "global_count": 0,
                })
            visible_node_ids = self._visible_node_ids_for_request(request)
        data = get_post_counts_by_node(tenant, post_type, visible_node_ids=visible_node_ids)
        return Response(data)

    @extend_schema(request=CommunityPostCreateSerializer, responses={201: CommunityPostCreateSerializer})
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant = getattr(request, "tenant", None)
        is_parent = getattr(request.user, "parent_profile", None) is not None
        request_student = (
            get_request_student_for_write(request)
            if is_parent
            else get_request_student(request)
        )
        if not tenant:
            return Response(
                {"detail": "tenant required", "code": "tenant_required"},
                status=status.HTTP_403_FORBIDDEN,
            )
        node_ids = _parse_node_ids(request.data)
        from apps.domains.community.models import ScopeNode
        valid_count = ScopeNode.objects.filter(tenant=tenant, id__in=node_ids).count()
        if valid_count != len(set(node_ids)):
            return Response({"detail": "현재 학원에 속하지 않는 노드가 포함되어 있습니다."}, status=status.HTTP_400_BAD_REQUEST)
        created_by = serializer.validated_data.get("created_by")
        if request_student is not None:
            created_by = request_student
        elif created_by is None and getattr(request.user, "student_profile", None):
            created_by = request.user.student_profile

        # Resolve post_type from request data (block_type FK 제거됨 — post_type SSOT)
        post_type = (request.data.get("post_type") or "").strip().lower()
        from apps.domains.community.models.post import VALID_POST_TYPES
        if post_type not in VALID_POST_TYPES:
            post_type = "board"

        if request_student is not None:
            writable_types = {"qna", "counsel"} if is_parent else self.STUDENT_WRITABLE_POST_TYPES
            if post_type not in writable_types:
                detail = (
                    "학부모 계정은 선택한 자녀의 질문과 상담 신청만 등록할 수 있습니다."
                    if is_parent
                    else "학생 계정은 자유게시판, 질문, 상담 신청만 등록할 수 있습니다."
                )
                return Response(
                    {"detail": detail},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if node_ids:
                return Response(
                    {"detail": "학생 계정은 게시 대상을 직접 지정할 수 없습니다."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            admin_only_fields = {"status", "is_urgent", "is_pinned", "published_at"} & set(request.data.keys())
            if admin_only_fields:
                return Response(
                    {"detail": "학생 계정은 운영 필드를 지정할 수 없습니다."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        # QnA는 작성자(created_by) 필수. 프로필 로드 전 제출 시 null 저장 방지.
        if post_type == "qna" and created_by is None:
            return Response(
                {
                    "detail": "프로필을 불러온 후 다시 시도해 주세요.",
                    "code": "profile_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        # 작성자 정보 resolve
        author_display_name = None
        author_role = "staff"
        if created_by is not None:
            author_display_name = getattr(created_by, "name", None)
            # 학부모가 자녀 컨텍스트로 작성한 경우 author_role=parent (답변 알림 대상 결정용)
            if getattr(request.user, "parent_profile", None) is not None:
                author_role = "parent"
            else:
                author_role = "student"
        elif request.user and request.user.is_authenticated:
            # 관리자/강사 작성
            staff = getattr(request.user, "staff", None) or getattr(request.user, "staff_profile", None)
            if staff and getattr(staff, "name", None):
                author_display_name = staff.name
            elif getattr(request.user, "first_name", None) or getattr(request.user, "last_name", None):
                author_display_name = f"{request.user.last_name}{request.user.first_name}".strip() or None

        # Sanitize HTML content server-side
        raw_content = serializer.validated_data["content"]
        safe_content = sanitize_html(raw_content) if raw_content else ""

        try:
            is_urgent = parse_bool(request.data.get("is_urgent", False), field_name="is_urgent")
            is_pinned = parse_bool(request.data.get("is_pinned", False), field_name="is_pinned")
        except ValidationError as e:
            return Response(e.detail, status=status.HTTP_400_BAD_REQUEST)
        post_status = str(request.data.get("status", "published") or "published").strip().lower()
        if post_status not in {"draft", "published", "archived"}:
            return Response({"detail": f"허용되지 않는 status: {post_status}"}, status=status.HTTP_400_BAD_REQUEST)
        if request_student is not None:
            is_urgent = False
            is_pinned = False
            post_status = "published"

        data = {
            "post_type": post_type,
            "title": serializer.validated_data["title"],
            "content": safe_content,
            "category_label": request.data.get("category_label"),
            "created_by": created_by,
            "author_display_name": author_display_name,
            "author_role": author_role,
            "is_urgent": is_urgent,
            "is_pinned": is_pinned,
            "status": post_status,
            "published_at": request.data.get("published_at") or None,
        }
        svc = CommunityService(tenant)
        lecture_id = request.data.get("qna_lecture_id")
        try:
            if lecture_id is not None:
                post = create_routed_question(request, svc, data, lecture_id)
            else:
                post = svc.create_post(data, node_ids)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if post_type == "qna" and author_role in ("student", "parent") and created_by is not None:
            try:
                from apps.domains.community.services.qna_notifications import notify_qna_created

                notify_qna_created(post, actor_user=request.user)
            except Exception as e:
                logger.warning("community qna created notification dispatch failed: post_id=%s err=%s", post.id, e)
        response = self.get_serializer(post).data
        if post_type == "qna" and author_role == "student":
            response["qna_lecture_id"] = lecture_id
        return Response(response, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def perform_update(self, serializer):
        """PATCH /posts/:id/ — sanitize content and retain student-field limits."""
        request = self.request
        if "qna_lecture_id" in request.data:
            raise ValidationError({"qna_lecture_id": "질문 작성 시에만 강의를 선택할 수 있습니다."})
        is_parent = getattr(request.user, "parent_profile", None) is not None
        request_student = (
            get_request_student_for_write(request)
            if is_parent
            else get_request_student(request)
        )
        if request_student is not None and not self._is_staff_request(request):
            forbidden = set(serializer.validated_data.keys()) - self.STUDENT_UPDATE_FIELDS
            if forbidden:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied("학생 계정은 제목, 내용, 분류만 수정할 수 있습니다.")
        # Content sanitization
        if "content" in serializer.validated_data:
            serializer.validated_data["content"] = sanitize_html(
                serializer.validated_data["content"]
            )
        if serializer.instance.post_type == "qna":
            # A stale serializer must never clear a trash marker or publish a private thread.
            serializer.instance = get_object_or_404(
                PostEntity.objects.select_for_update(), tenant=request.tenant, pk=serializer.instance.pk, post_type="qna",
            )
            if serializer.validated_data.get("post_type", "qna") != "qna":
                raise ValidationError({"post_type": "질문을 다른 게시판으로 변경할 수 없습니다."})
        if serializer.instance.post_type in ("notice", "materials"):
            # A concurrent edit to the body must not revert a newer folder selection.
            current = get_object_or_404(
                PostEntity.objects.select_for_update(), tenant=request.tenant, pk=serializer.instance.pk,
            )
            next_type = serializer.validated_data.get("post_type", current.post_type)
            if next_type not in ("notice", "materials") and (
                current.resource_folder_id or current.attachments.filter(watermark_level__isnull=False).exists()
            ):
                raise ValidationError({"post_type": "폴더와 보호 설정을 먼저 확인해 주세요."})
            serializer.instance = current
        serializer.save()

    @action(detail=True, methods=["patch"], url_path="nodes")
    def update_nodes(self, request, pk=None):
        """PATCH /posts/:id/nodes/ body: { node_ids: [1,2,3] }"""
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        if not self._can_manage_post_nodes(request):
            return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)
        node_ids = _parse_node_ids(request.data, required=True)
        from apps.domains.community.models import ScopeNode
        valid_count = ScopeNode.objects.filter(tenant=tenant, id__in=node_ids).count()
        if valid_count != len(set(node_ids)):
            return Response({"detail": "현재 학원에 속하지 않는 노드가 포함되어 있습니다."}, status=status.HTTP_400_BAD_REQUEST)
        svc = CommunityService(tenant)
        svc.update_post_nodes(int(pk), node_ids)
        post = get_post_by_id(tenant, int(pk))
        if not post:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(self.get_serializer(post).data)

    @extend_schema(
        request=inline_serializer(
            name="QnaPhotoReply",
            fields={
                "content": serializers.CharField(required=False, allow_blank=True),
                "idempotency_key": serializers.RegexField(regex=r"^[A-Za-z0-9_-]{16,80}$"),
                "expected_reply_version": serializers.RegexField(regex=r"^[0-9]{1,19}:[0-9]{1,19}$", required=False),
                "files": serializers.ListField(child=serializers.FileField(), min_length=1, max_length=10),
            },
        ),
        responses={200: PostReplySerializer, 201: PostReplySerializer},
    )
    @action(detail=True, methods=["post"], url_path="replies/with-images", parser_classes=[MultiPartParser])
    def photo_reply(self, request, pk=None):
        return self.replies(request, pk, with_images=True)

    @extend_schema(methods=["GET"], responses=PostReplySerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=inline_serializer(
            name="CommunityReplyWrite",
            fields={
                "content": serializers.CharField(),
                "parent_reply": serializers.IntegerField(required=False, allow_null=True),
                "idempotency_key": serializers.RegexField(regex=r"^[A-Za-z0-9_-]{16,80}$", required=False),
                "expected_reply_version": serializers.RegexField(regex=r"^[0-9]{1,19}:[0-9]{1,19}$", required=False),
            },
        ),
        responses={200: PostReplySerializer, 201: PostReplySerializer},
    )
    @action(detail=True, methods=["get", "post"], url_path="replies")
    def replies(self, request, pk=None, *, with_images=False):
        """GET/POST /posts/:id/replies/ — 답변 목록 조회, 답변 등록(선생/관리자)."""
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        # 가시성 게이트 — 학생이 다른 학생의 QnA/counsel 댓글 조회/작성 차단(2026-05-11 보안 리뷰).
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "GET":
            # like_count annotation 추가(2026-05-11 latency 최적화 — N+1 제거)
            from django.db.models import Count
            qs = (
                PostReply.objects.filter(post=post, tenant=tenant)
                .select_related("created_by")
                .prefetch_related("attachments")
                .annotate(
                    like_count_anno=Count("likes", distinct=True),
                    is_liked_anno=Exists(
                        PostReplyLike.objects.filter(
                            tenant=tenant,
                            reply_id=OuterRef("pk"),
                            user_id=request.user.id,
                        )
                    ),
                )
                .order_by("created_at")
            )
            serializer = PostReplySerializer(qs, many=True, context={"request": request})
            return Response(serializer.data)

        # POST: 답변 등록
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("댓글 작성")
        # 자료실은 일방향 다운로드용 — 모든 사용자(staff 포함) 댓글 차단
        # (정책 SSOT: models/post.py:DOWNLOAD_ONLY_POST_TYPES)
        from apps.domains.community.models.post import DOWNLOAD_ONLY_POST_TYPES, support_kind_for_post
        post_type = getattr(post, "post_type", "")
        if post_type in DOWNLOAD_ONLY_POST_TYPES:
            return Response(
                {"detail": "자료실에는 댓글을 등록할 수 없습니다."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # 학생 권한:
        #   - 공지/게시판: 댓글 가능
        #   - QnA/Counsel: 답변은 staff 전용 — 본인 글이라도 self-reply 차단 (B-2)
        request_student = get_request_student(request)
        if request_student is not None:
            from apps.domains.community.models.post import STUDENT_PUBLIC_POST_TYPES
            is_public = post_type in STUDENT_PUBLIC_POST_TYPES
            if not is_public:
                return Response(
                    {"detail": "QnA·상담 신청에는 학생이 답변을 등록할 수 없습니다."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        if with_images:
            if post_type != "qna" or not self._is_staff_request(request):
                return Response(
                    {"detail": "QnA 답변에만 교직원이 사진을 첨부할 수 있습니다."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if request.data.get("parent_reply"):
                raise ValidationError({"detail": "QnA 질문에 직접 답변해 주세요."})

        request_key = expected_version = None
        uploads = []
        if post_type == "qna":
            if "expected_reply_version" in request.data:
                expected_version = request.data["expected_reply_version"]
                if not isinstance(expected_version, str) or not re.fullmatch(r"[0-9]{1,19}:[0-9]{1,19}", expected_version):
                    raise ValidationError({"detail": "답변 목록을 다시 확인해 주세요."})
            if with_images or expected_version is not None or "idempotency_key" in request.data:
                raw_key = request.data.get("idempotency_key")
                try:
                    request_key = normalize_idempotency_key(raw_key) if isinstance(raw_key, str) else None
                except ValueError:
                    request_key = None
                if not request_key:
                    raise ValidationError({"detail": "답변 등록 요청 키가 올바르지 않습니다."})
            if with_images:
                prefix = reply_image_prefix(post, request.user.pk, request_key)
                uploads = plan_reply_images(files=request.FILES.getlist("files"), prefix=prefix)
            elif request.FILES:
                raise ValidationError({"detail": "사진은 사진 답변으로 등록해 주세요."})
        elif "expected_reply_version" in request.data:
            raise ValidationError({"detail": "질문에서만 답변 상태를 확인할 수 있습니다."})

        serializer = PostReplySerializer(
            data={"content": request.data.get("content", "")} if with_images else request.data,
            partial=False,
            context={"request": request, "view": self, "post": post, "allow_blank_content": with_images},
        )
        serializer.is_valid(raise_exception=True)

        # 답글 nesting (2026-05-11): parent_reply_id 받아서 답글로 저장.
        # 잘못된 ID/타 post의 reply 차단 — 같은 post의 reply만 허용. depth 1까지만 (답글의 답글 X).
        parent_reply = serializer.validated_data.get("parent_reply") if hasattr(serializer, "validated_data") else None
        if parent_reply is not None:
            if parent_reply.post_id != post.id or parent_reply.tenant_id != tenant.id:
                return Response({"detail": "답글 대상이 잘못되었습니다."}, status=status.HTTP_400_BAD_REQUEST)
            # depth 제한: 답글에 답글은 차단 (UI 복잡도 + nesting 폭주 방지)
            if parent_reply.parent_reply_id is not None:
                return Response({"detail": "답글에는 다시 답글을 등록할 수 없습니다."}, status=status.HTTP_400_BAD_REQUEST)

        created_by = None
        author_display_name = None
        author_role = "staff"
        if request_student is not None:
            created_by = request_student
            author_display_name = getattr(request_student, "name", None)
            author_role = "student"
        else:
            # Staff: 이름 resolve
            staff = getattr(request.user, "staff", None) or getattr(request.user, "staff_profile", None)
            if staff and getattr(staff, "name", None):
                author_display_name = staff.name
            elif request.user:
                author_display_name = f"{request.user.last_name}{request.user.first_name}".strip() or None

        # 🔐 XSS 방지: 댓글 content sanitize (2026-05-11 보안 리뷰 H2: 무조건 적용)
        # frontend는 plain text textarea를 보내고 HTML 렌더이므로 빈 문자열도 sanitize 통과 — defense in depth.
        serializer.validated_data["content"] = sanitize_html(serializer.validated_data.get("content") or "")

        def save_reply(*, qna_request_key=None):
            return serializer.save(
                post=post, tenant=tenant, created_by=created_by,
                author_display_name=author_display_name, author_role=author_role,
                parent_reply=parent_reply, qna_request_key=qna_request_key,
            )

        if post_type == "qna":
            reply, created = create_qna_reply(
                post=post, actor=request.user, request_key=request_key, expected_version=expected_version,
                content=serializer.validated_data["content"], parent_reply=parent_reply,
                uploads=uploads, save_reply=save_reply,
            )
            if not created:
                return Response(PostReplySerializer(reply).data)
        elif post_type == "board" and support_kind_for_post(post):
            # Support follow-ups are board replies with a transactional mail event.
            with transaction.atomic():
                reply = save_reply()
        else:
            reply = save_reply()

        # 알림톡: staff가 학생/학부모 글(QnA/상담)에 답변 등록 시 발송.
        # 발송 대상은 글 작성자(author_role)에 따라 분기:
        #   - student 작성: QnA→학생, 상담→학생+학부모
        #   - parent 작성: QnA·상담 모두 학부모만 (학부모가 본인 자격으로 쓴 글)
        suppress_qna_notification = False
        if post.post_type == "qna":
            try:
                from apps.domains.community.services.qna_notifications import should_suppress_qna_notification

                suppress_qna_notification = should_suppress_qna_notification(post)
            except Exception as e:
                logger.warning("community qna notification suppression check failed: post_id=%s err=%s", post.id, e)

        if (
            author_role == "staff"
            and post.post_type in ("qna", "counsel")
            and post.created_by_id
            and not suppress_qna_notification
        ):
            category_fallback = "QnA" if post.post_type == "qna" else "상담"
            ctx = {
                "강의명": (post.category_label or category_fallback),
                "차시명": (post.title or ""),
                "_domain_object_id": f"reply:{reply.id}",
                "_source_domain": "community",
                "_source_use_case": f"community.{post.post_type}_answered",
                "_actor_id": str(getattr(request.user, "id", "") or ""),
            }
            trigger = "qna_answered" if post.post_type == "qna" else "counsel_answered"
            post_author_role = getattr(post, "author_role", "") or "student"
            if post_author_role == "parent":
                send_targets = ("parent",)
            elif post.post_type == "counsel" and not jsw_enabled(request.tenant):
                send_targets = ("student", "parent")
            else:  # qna + student
                send_targets = ("student",)

            try:
                send_event_notification = get_reply_event_notifier()
            except Exception as e:
                logger.warning("community reply primary notification unavailable: post_id=%s err=%s", post.id, e)
                send_event_notification = None

            for send_to in send_targets:
                sent = False
                if send_event_notification is not None:
                    try:
                        sent = send_event_notification(
                            tenant=tenant, trigger=trigger,
                            student=post.created_by, send_to=send_to, context=ctx,
                        )
                    except Exception as e:
                        logger.warning(
                            "community reply primary notification failed: post_id=%s trigger=%s send_to=%s err=%s",
                            post.id,
                            trigger,
                            send_to,
                            e,
                        )
                if post.post_type == "qna" and not sent:
                    try:
                        from apps.domains.community.services.qna_notifications import notify_qna_answered

                        notify_qna_answered(post, reply, send_to=send_to, actor_user=request.user)
                    except Exception as e:
                        logger.warning(
                            "community qna reply fallback notification failed: post_id=%s send_to=%s err=%s",
                            post.id,
                            send_to,
                            e,
                        )

        return Response(PostReplySerializer(reply).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="attachments")
    def upload_attachments(self, request, pk=None):
        """POST /posts/:id/attachments/ — 첨부파일 업로드 (multipart)."""
        tenant = _get_tenant_from_request(request)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        is_parent = getattr(request.user, "parent_profile", None) is not None
        if is_parent and post.post_type not in {"qna", "counsel"}:
            return self._parent_read_only_response("첨부파일 업로드")
        # 학생과 학부모는 현재 선택된 본인/자녀의 글에만 첨부 가능
        request_student = (
            get_request_student_for_write(request)
            if is_parent
            else get_request_student(request)
        )
        if request_student is not None and post.created_by_id != request_student.id:
            return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)

        files = request.FILES.getlist("files")
        if not files:
            return Response({"detail": "파일이 없습니다."}, status=status.HTTP_400_BAD_REQUEST)

        # Step 1: Pre-validate ALL files (size + MIME + extension) before any upload
        for f in files:
            if f.size > MAX_ATTACHMENT_SIZE:
                return Response(
                    {"detail": f"파일 '{f.name}'이(가) 50MB를 초과합니다."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            allowed, reason = is_attachment_allowed(f.name or "", f.content_type or "")
            if not allowed:
                return Response(
                    {"detail": f"파일 '{f.name}': {reason}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            supplied_key = normalize_idempotency_key(
                request.data.get("idempotency_key")
            )
        except ValueError:
            return Response(
                {"detail": "첨부 재시도 키 형식이 올바르지 않습니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        upload_key = supplied_key or uuid.uuid4().hex
        batch_prefix = (
            f"tenants/{tenant.id}/community/posts/{post.id}/uploads/{upload_key}/"
        )
        planned_uploads = []
        for index, f in enumerate(files):
            safe_name = sanitize_filename(f.name)
            content_hasher = hashlib.sha256()
            for chunk in f.chunks():
                content_hasher.update(chunk)
            f.seek(0)
            content_hash = content_hasher.hexdigest()
            name_hash = hashlib.sha256(safe_name.encode()).hexdigest()[:8]
            r2_key = (
                f"{batch_prefix}{index}_{content_hash[:16]}_{name_hash}_{safe_name}"
            )
            planned_uploads.append(
                (r2_key, safe_name, f.size, f.content_type, f)
            )

        from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage, delete_object_r2_storage

        uploaded = []  # list of (r2_key, original_name, size_bytes, content_type)
        try:
            # Serialize attachment batches per post. This makes a concurrent retry
            # wait until the first transaction can be reused or rolled back.
            with transaction.atomic():
                if not PostEntity.objects.select_for_update().filter(pk=post.pk, tenant=tenant).exists():
                    return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
                existing_batch = list(
                    PostAttachment.objects.filter(
                        post=post,
                        tenant=tenant,
                        r2_key__startswith=batch_prefix,
                    ).order_by("r2_key")
                )
                if existing_batch:
                    expected = {
                        r2_key: (
                            safe_name,
                            size_bytes,
                            content_type or "application/octet-stream",
                        )
                        for (
                            r2_key,
                            safe_name,
                            size_bytes,
                            content_type,
                            _,
                        ) in planned_uploads
                    }
                    actual = {
                        attachment.r2_key: (
                            attachment.original_name,
                            attachment.size_bytes,
                            attachment.content_type,
                        )
                        for attachment in existing_batch
                    }
                    if actual != expected:
                        return Response(
                            {
                                "detail": (
                                    "같은 첨부 재시도 키가 다른 파일에 "
                                    "사용되었습니다."
                                )
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    created = existing_batch
                    response_status = status.HTTP_200_OK
                else:
                    existing_count = PostAttachment.objects.filter(
                        post=post,
                        tenant=tenant,
                    ).count()
                    if existing_count + len(files) > MAX_ATTACHMENTS_PER_POST:
                        return Response(
                            {
                                "detail": (
                                    "첨부파일은 최대 "
                                    f"{MAX_ATTACHMENTS_PER_POST}개까지 가능합니다."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                    created = []
                    # Post → exact object keys, matching deletion. The cleanup
                    # processor takes only key locks and never waits on a post.
                    lock_storage_object_keys(
                        tenant_id=tenant.id, object_keys=[item[0] for item in planned_uploads],
                    )
                    for (
                        r2_key,
                        safe_name,
                        file_size,
                        content_type,
                        f,
                    ) in planned_uploads:
                        upload_fileobj_to_r2_storage(
                            fileobj=f,
                            key=r2_key,
                            content_type=(
                                content_type or "application/octet-stream"
                            ),
                        )
                        uploaded.append(
                            (r2_key, safe_name, file_size, content_type)
                        )
                        att = PostAttachment.objects.create(
                            tenant=tenant,
                            post=post,
                            r2_key=r2_key,
                            original_name=safe_name,
                            size_bytes=file_size,
                            content_type=(
                                content_type or "application/octet-stream"
                            ),
                        )
                        created.append(att)
                        logger.info(
                            "PostAttachment created: post=%s, file=%s, key=%s",
                            post.id,
                            safe_name,
                            r2_key,
                        )
                    response_status = status.HTTP_201_CREATED

            if post.post_type == "qna" and response_status == status.HTTP_201_CREATED:
                _dispatch_qna_matchup(post, created, tenant)

            serializer = PostAttachmentSerializer(created, many=True, context={"attachment_post_type": post.post_type})
            return Response(serializer.data, status=response_status)
        except Exception:
            # Reacquire the same post lock before cleanup. A waiting retry either
            # uploads after cleanup, or commits first and makes us skip its key.
            with transaction.atomic():
                PostEntity.all_objects.select_for_update().get(
                    pk=post.pk,
                    tenant=tenant,
                )
                for r2_key, *_ in uploaded:
                    if PostAttachment.objects.filter(r2_key=r2_key).exists():
                        continue
                    try:
                        delete_object_r2_storage(key=r2_key)
                    except Exception:
                        logger.warning("R2 orphan cleanup failed: key=%s", r2_key)
            raise

    @action(detail=True, methods=["get"], url_path=r"attachments/(?P<att_id>[^/.]+)/download")
    def download_attachment(self, request, pk=None, att_id=None):
        """GET /posts/:id/attachments/:att_id/download/ — presigned download URL 리다이렉트."""
        tenant = _get_tenant_from_request(request)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            att = PostAttachment.objects.get(id=int(att_id), post=post, tenant=tenant)
        except (PostAttachment.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        from apps.domains.community.services.attachment_urls import build_attachment_download_url, resource_file_in_scope

        if post.post_type in ("notice", "materials") and not resource_file_in_scope(att):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if att.watermark_level:
            return Response({
                "code": "protected_attachment",
                "detail": "보호된 자료입니다. 앱을 새로고침한 뒤 자료함에서 열어 주세요.",
            }, status=status.HTTP_409_CONFLICT)
        url = build_attachment_download_url(att, expires_in=3600, force_download=True)
        return Response({"url": url, "original_name": att.original_name})

    @action(detail=True, methods=["delete"], url_path=r"attachments/(?P<att_id>[^/.]+)")
    def delete_attachment(self, request, pk=None, att_id=None):
        """DELETE /posts/:id/attachments/:att_id/ — 첨부파일 삭제."""
        tenant = _get_tenant_from_request(request)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        try:
            with transaction.atomic():
                post = PostEntity.objects.select_for_update().filter(tenant=tenant, pk=int(pk)).first()
                if not post or not self._post_visible_to_request(request, post):
                    return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
                is_parent = getattr(request.user, "parent_profile", None) is not None
                if is_parent and post.post_type not in {"qna", "counsel"}:
                    return self._parent_read_only_response("첨부파일 삭제")
                request_student = (
                    get_request_student_for_write(request)
                    if is_parent
                    else get_request_student(request)
                )
                if request_student is not None and post.created_by_id != request_student.id:
                    return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)
                try:
                    att = PostAttachment.objects.select_for_update().get(id=int(att_id), post=post, tenant=tenant)
                except (PostAttachment.DoesNotExist, ValueError, TypeError):
                    return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
                from apps.domains.community.models import support_kind_for_post
                if support_kind_for_post(post):
                    return Response(
                        {"detail": "지원 문의 첨부파일은 제출 후 삭제할 수 없습니다."},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                deleted, intent_ids = delete_post_content(post=post, attachment=att)
        except CommunityDeleteScopeError:
            return self._delete_scope_mismatch_response()
        return self._content_deleted_response(tenant.id, deleted, intent_ids)

    @action(detail=True, methods=["patch", "delete"], url_path=r"replies/(?P<reply_id>[^/.]+)")
    def reply_detail(self, request, pk=None, reply_id=None):
        """PATCH/DELETE /posts/:id/replies/:reply_id/ — 답변 수정/삭제."""
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("댓글 수정/삭제")
        post = get_post_by_id(tenant, int(pk))
        # 가시성 게이트 — 학생이 타인 비공개 글 댓글 수정/삭제 차단(2026-05-11 보안 리뷰).
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            reply_id = int(reply_id)
        except (TypeError, ValueError):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        from apps.domains.community.models import support_kind_for_post

        request_student = get_request_student(request)
        try:
            with transaction.atomic():
                locked_post = get_object_or_404(PostEntity.objects.select_for_update(), pk=post.pk, tenant=tenant)
                reply = get_object_or_404(PostReply, pk=reply_id, post=locked_post, tenant=tenant)
                if support_kind_for_post(locked_post):
                    return Response(
                        {"detail": "지원 문의의 대화 기록은 제출 후 수정하거나 삭제할 수 없습니다."},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                if request_student is not None and reply.created_by_id != request_student.id:
                    return Response({"detail": "권한이 없습니다."}, status=status.HTTP_403_FORBIDDEN)

                if request.method == "DELETE":
                    if locked_post.post_type == "qna":
                        qna_trash.move_to_trash(request, locked_post, reply)
                        return Response(status=status.HTTP_204_NO_CONTENT)
                    deleted, intent_ids = delete_reply_content(post=locked_post, reply=reply)
                else:
                    serializer = PostReplySerializer(
                        reply,
                        data=request.data,
                        partial=True,
                        context={
                            "request": request, "view": self, "post": locked_post,
                            "allow_blank_content": locked_post.post_type == "qna" and reply.attachments.exists(),
                        },
                    )
                    serializer.is_valid(raise_exception=True)
                    if "content" in serializer.validated_data:
                        serializer.validated_data["content"] = sanitize_html(serializer.validated_data["content"])
                    serializer.save()
                    return Response(serializer.data)
        except CommunityDeleteScopeError:
            return self._delete_scope_mismatch_response()
        return self._content_deleted_response(tenant.id, deleted, intent_ids)

    @action(detail=True, methods=["post", "delete"], url_path="like")
    def like(self, request, pk=None):
        """POST/DELETE /posts/:id/like/ — 글 좋아요 토글.

        - 인증 필수(TenantResolvedAndMember). 비로그인 외부인 차단.
        - 가시성 게이트(2026-05-11 보안 리뷰): retrieve와 동일한 visibility 적용 →
          타인 QnA/counsel 같은 비공개 글에 학생이 reaction 우회 차단.
        - unique (post, user): 같은 사용자가 같은 글에 좋아요 1회.
        - POST: 좋아요 생성(이미 있으면 그대로). DELETE: 좋아요 제거.
        - 응답: {liked: bool, count: int}
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        if not user or not user.is_authenticated:
            return Response({"detail": "authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("좋아요")

        if request.method == "DELETE":
            PostLike.objects.filter(post=post, user=user, tenant=tenant).delete()
            liked = False
        else:
            # 방어적: tenant까지 lookup에 포함해 cross-tenant 잔존 row가 reuse되지 않도록.
            PostLike.objects.get_or_create(post=post, user=user, tenant=tenant)
            liked = True

        count = PostLike.objects.filter(post=post, tenant=tenant).count()
        return Response({"liked": liked, "count": count})

    @action(detail=True, methods=["post", "delete"], url_path=r"replies/(?P<reply_id>[^/.]+)/like")
    def reply_like(self, request, pk=None, reply_id=None):
        """POST/DELETE /posts/:id/replies/:reply_id/like/ — 댓글 좋아요 토글.

        post visibility 게이트 동일 적용(2026-05-11 보안 리뷰).
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            reply = PostReply.objects.get(post=post, id=int(reply_id), tenant=tenant)
        except (PostReply.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        if not user or not user.is_authenticated:
            return Response({"detail": "authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("댓글 좋아요")

        if request.method == "DELETE":
            PostReplyLike.objects.filter(reply=reply, user=user, tenant=tenant).delete()
            liked = False
        else:
            PostReplyLike.objects.get_or_create(reply=reply, user=user, tenant=tenant)
            liked = True

        count = PostReplyLike.objects.filter(reply=reply, tenant=tenant).count()
        return Response({"liked": liked, "count": count})

    @action(detail=True, methods=["get"], url_path="neighbors")
    def neighbors(self, request, pk=None):
        """GET /posts/:id/neighbors/ — 같은 post_type/published 내 prev/next 글 id+title.

        cafe.naver 스타일 글 상세 하단 "◀ 이전글 / 다음글 ▶". 가시성 게이트 적용.
        ordering: -created_at(default). 학생 시점은 STUDENT_PUBLIC_POST_TYPES만 보임.
        """
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        # 학생 권한 시 STUDENT_PUBLIC_POST_TYPES만, staff는 모든 post_type 동일 그룹.
        from apps.domains.community.models.post import STUDENT_PUBLIC_POST_TYPES
        from apps.domains.community.models import PostEntity, platform_support_q
        from django.db.models import Q as _Q
        siblings = PostEntity.objects.filter(
            tenant=tenant,
            post_type=post.post_type,
            status="published",
        ).exclude(platform_support_q())
        if not self._is_staff_request(request):
            visible_node_ids = self._visible_node_ids_for_request(request)
            siblings = siblings.filter(
                _Q(mappings__isnull=True) | _Q(mappings__node_id__in=visible_node_ids)
            ).distinct()
            # 학생/외부: STUDENT_PUBLIC_POST_TYPES만 그룹화 + 자신 작성 외 비공개 차단
            if post.post_type not in STUDENT_PUBLIC_POST_TYPES:
                # qna/counsel은 본인 작성만 — 본인 글 그룹 내 prev/next
                rs = get_request_student(request)
                if rs is None:
                    return Response({"prev": None, "next": None})
                siblings = siblings.filter(created_by=rs)
            siblings = siblings.filter(_Q(created_by__isnull=True) | _Q(created_by__deleted_at__isnull=True))
            if post.post_type in ("notice", "materials"):
                from apps.domains.community.services.resource_library import visible_resources

                siblings = visible_resources(tenant, visible_node_ids).filter(post_type=post.post_type)
        # prev = 더 이전(작은 created_at), next = 더 이후(큰 created_at)
        prev_post = (
            siblings.filter(created_at__lt=post.created_at)
            .order_by("-created_at").values("id", "title").first()
        )
        next_post = (
            siblings.filter(created_at__gt=post.created_at)
            .order_by("created_at").values("id", "title").first()
        )
        return Response({
            "prev": prev_post,
            "next": next_post,
        })

    @action(detail=True, methods=["post"], url_path="report")
    def report_post(self, request, pk=None):
        """POST /posts/:id/report/ — 글 신고. body: {reason, detail?}. unique(post, user)."""
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        user = request.user
        if not user or not user.is_authenticated:
            return Response({"detail": "authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("신고")
        reason = (request.data.get("reason") or CommunityReport.REASON_OTHER).strip()[:20]
        if reason not in dict(CommunityReport.REASON_CHOICES):
            reason = CommunityReport.REASON_OTHER
        detail = (request.data.get("detail") or "").strip()[:1000]
        _, created = CommunityReport.objects.get_or_create(
            tenant=tenant,
            target_type=CommunityReport.TARGET_POST,
            target_id=post.id,
            reporter=user,
            defaults={"reason": reason, "detail": detail},
        )
        return Response({"reported": True, "duplicate": not created})

    @action(detail=True, methods=["post"], url_path=r"replies/(?P<reply_id>[^/.]+)/report")
    def report_reply(self, request, pk=None, reply_id=None):
        """POST /posts/:id/replies/:reply_id/report/ — 댓글 신고."""
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"detail": "tenant required"}, status=status.HTTP_403_FORBIDDEN)
        post = get_post_by_id(tenant, int(pk))
        if not post or not self._post_visible_to_request(request, post):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            reply = PostReply.objects.get(post=post, id=int(reply_id), tenant=tenant)
        except (PostReply.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        user = request.user
        if not user or not user.is_authenticated:
            return Response({"detail": "authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        if getattr(request.user, "parent_profile", None) is not None:
            return self._parent_read_only_response("댓글 신고")
        reason = (request.data.get("reason") or CommunityReport.REASON_OTHER).strip()[:20]
        if reason not in dict(CommunityReport.REASON_CHOICES):
            reason = CommunityReport.REASON_OTHER
        detail = (request.data.get("detail") or "").strip()[:1000]
        _, created = CommunityReport.objects.get_or_create(
            tenant=tenant,
            target_type=CommunityReport.TARGET_REPLY,
            target_id=reply.id,
            reporter=user,
            defaults={"reason": reason, "detail": detail},
        )
        return Response({"reported": True, "duplicate": not created})


def _dispatch_qna_matchup(post, attachments, tenant):
    """Q&A 이미지 첨부 시 자동 매치업 검색 디스패치."""
    image_atts = [a for a in attachments if (a.content_type or "").startswith("image/")]
    if not image_atts:
        return

    att = image_atts[0]  # 첫 번째 이미지만 검색

    try:
        result = dispatch_qna_matchup_search(
            post=post,
            attachment=att,
            tenant=tenant,
        )
        logger.info(
            "QNA_MATCHUP_DISPATCHED | post_id=%s | att_id=%s | ok=%s",
            post.id, att.id, result.get("ok") if isinstance(result, dict) else True,
        )
    except Exception:
        logger.warning("QNA_MATCHUP_DISPATCH_FAILED | post_id=%s", post.id, exc_info=True)
