from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from apps.domains.community.models import PostEntity, PostMapping, ScopeNode, PostTemplate, PostReply, PostAttachment


class ScopeNodeMinimalSerializer(serializers.ModelSerializer):
    """매핑된 노드 태그용. session이 null(COURSE 노드)일 때 session_title 안전 처리."""
    lecture_title = serializers.CharField(source="lecture.title", read_only=True)
    session_title = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ScopeNode
        fields = ["id", "level", "lecture", "session", "lecture_title", "session_title"]

    def get_session_title(self, obj) -> str | None:
        if not getattr(obj, "session_id", None):
            return None
        session = getattr(obj, "session", None)
        return getattr(session, "title", None) if session else None


class PostMappingSerializer(serializers.ModelSerializer):
    node_detail = ScopeNodeMinimalSerializer(source="node", read_only=True)

    class Meta:
        model = PostMapping
        fields = ["id", "post", "node", "node_detail", "created_at"]


class PostAttachmentSerializer(serializers.ModelSerializer):
    # 첨부 이미지를 글 본문에 즉시 표시할 수 있도록 presigned URL 노출.
    # 2026-05-30: tchul 박철과학 학원장 신고 — 학생이 이미지로 질문하면
    # AI 매치업 분석 PENDING 동안 이미지 자체도 화면에 안 떴음. 매치업과
    # 무관하게 이미지 먼저 보여줘야 학원장이 바로 답변할 수 있다.
    download_url = serializers.SerializerMethodField(read_only=True)
    resource_open = serializers.SerializerMethodField(read_only=True)
    can_preview = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = PostAttachment
        fields = [
            "id",
            "original_name",
            "size_bytes",
            "content_type",
            "created_at",
            "download_url",
            "resource_open",
            "can_preview",
        ]
        read_only_fields = fields

    def get_resource_open(self, obj) -> bool:
        if not isinstance(obj, PostAttachment):
            return False
        post_type = self.context.get("attachment_post_type")
        return (post_type or obj.post.post_type) in ("notice", "materials")

    def get_can_preview(self, obj) -> bool:
        if not self.get_resource_open(obj):
            return False
        from apps.domains.community.services.resource_files import preview_type

        return bool(preview_type(obj))

    def get_download_url(self, obj) -> str | None:
        if not obj.r2_key:
            return None
        try:
            from apps.domains.community.services.attachment_urls import build_attachment_download_url

            return build_attachment_download_url(obj, expires_in=3600, force_download=False)
        except Exception:
            return None


class PostReplySerializer(serializers.ModelSerializer):
    """QnA 답변 조회/생성. question 필드는 프론트 Answer 타입 호환용(post_id)."""
    question = serializers.IntegerField(source="post_id", read_only=True)
    created_by_display = serializers.SerializerMethodField(read_only=True)
    like_count = serializers.SerializerMethodField(read_only=True)
    is_liked = serializers.SerializerMethodField(read_only=True)
    attachments = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.context.get("allow_blank_content"):
            self.fields["content"].allow_blank = True
        # 2026-05-11 보안 리뷰 M2: parent_reply queryset을 tenant + post로 scope.
        # DRF 기본은 PrimaryKeyRelatedField가 global queryset 사용 → cross-tenant ID 존재 여부 timing 누출.
        # context에서 tenant + post 받으면 그에 맞춰 제한. view에서 직접 추가 검증도 유지(defense in depth).
        request = self.context.get("request") if hasattr(self, "context") else None
        tenant = getattr(request, "tenant", None) if request else None
        view = self.context.get("view") if hasattr(self, "context") else None
        post = self.context.get("post") if hasattr(self, "context") else None
        if tenant and "parent_reply" in self.fields:
            try:
                post_id = getattr(post, "id", None) or (view.kwargs.get("pk") if view else None)
                qs = PostReply.objects.filter(tenant=tenant)
                if post_id:
                    qs = qs.filter(post_id=int(post_id))
                self.fields["parent_reply"].queryset = qs
            except (AttributeError, TypeError, ValueError):
                pass  # context 없으면 그대로(view-level 검증으로 차단)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        parent_reply = attrs.get("parent_reply")
        if parent_reply is None:
            return attrs

        request = self.context.get("request") if hasattr(self, "context") else None
        tenant = getattr(request, "tenant", None) if request else None
        post = self.context.get("post") if hasattr(self, "context") else None
        if post is None and self.instance is not None:
            post = getattr(self.instance, "post", None)

        if tenant is not None and parent_reply.tenant_id != tenant.id:
            raise serializers.ValidationError({"parent_reply": "답글 대상이 잘못되었습니다."})
        if post is not None and parent_reply.post_id != post.id:
            raise serializers.ValidationError({"parent_reply": "답글 대상이 잘못되었습니다."})
        if parent_reply.parent_reply_id is not None:
            raise serializers.ValidationError({"parent_reply": "답글에는 다시 답글을 등록할 수 없습니다."})
        return attrs

    @extend_schema_field(PostAttachmentSerializer(many=True))
    def get_attachments(self, obj):
        from apps.domains.community.services.attachment_urls import reply_image_namespace

        prefix = reply_image_namespace(obj.tenant_id, obj.post_id)
        images = [image for image in obj.attachments.all() if image.r2_key.startswith(prefix)]
        return PostAttachmentSerializer(images, many=True).data

    class Meta:
        model = PostReply
        fields = ["id", "post", "question", "content", "created_by", "created_by_display", "author_role", "created_at", "like_count", "is_liked", "parent_reply", "attachments"]
        read_only_fields = ["post", "created_by", "author_role", "created_at"]

    def get_like_count(self, obj):
        # annotation 우선, 미존재 시 count() fallback (단건 조회 path)
        n = getattr(obj, "like_count_anno", None)
        if n is not None:
            return n
        try:
            return obj.likes.count()
        except Exception:
            return 0

    def get_is_liked(self, obj):
        annotated = getattr(obj, "is_liked_anno", None)
        if annotated is not None:
            return bool(annotated)
        # 2026-05-11 보안 리뷰 H1: 방어적 tenant_id 필터 추가.
        # 현 모델은 obj.likes(=related_name=likes)가 이미 FK 통해 obj의 tenant로 제약되지만,
        # 향후 모델 리팩토링에 견고하도록 명시적 tenant 필터를 둠.
        request = self.context.get("request") if hasattr(self, "context") else None
        user = getattr(request, "user", None) if request else None
        if not user or not getattr(user, "is_authenticated", False):
            return False
        try:
            return obj.likes.filter(user_id=user.id, tenant_id=getattr(obj, "tenant_id", None)).exists()
        except Exception:
            return False

    def get_created_by_display(self, obj):
        author_role = (getattr(obj, "author_role", None) or "").lower()
        created_by = getattr(obj, "created_by", None)
        # 1) 학생 작성인데 FK가 NULL → 하드 삭제된 학생
        if author_role == "student" and created_by is None:
            return "삭제된 학생"
        # 2) author_display_name (저장된 이름)
        display = getattr(obj, "author_display_name", None)
        if display:
            return display
        # 3) Student FK 살아있고 soft-delete 표시
        if created_by:
            if getattr(created_by, "deleted_at", None):
                return "삭제된 학생"
            return getattr(created_by, "name", None)
        # 4) 관리자 (레거시)
        return "관리자"

    def create(self, validated_data):
        post = validated_data.pop("post")
        created_by = validated_data.pop("created_by", None)
        tenant = validated_data.pop("tenant", None)
        author_display_name = validated_data.pop("author_display_name", None)
        author_role = validated_data.pop("author_role", "staff")
        parent_reply = validated_data.pop("parent_reply", None)
        # 추가 sanitize defense — view에서 이미 적용되지만 create path 직접 호출에도 안전 (보안 H2 follow-up).
        from apps.domains.community.services.html_sanitizer import sanitize_html
        safe_content = sanitize_html(validated_data.get("content") or "")
        return PostReply.objects.create(
            post=post,
            tenant_id=tenant.id if tenant else post.tenant_id,
            content=safe_content,
            created_by=created_by,
            author_display_name=author_display_name,
            author_role=author_role,
            parent_reply=parent_reply,
            qna_request_key=validated_data.get("qna_request_key"),
        )


class PostEntitySerializer(serializers.ModelSerializer):
    content = serializers.CharField(allow_blank=True, required=False, default="")

    mappings = serializers.SerializerMethodField()
    attachments = serializers.SerializerMethodField()
    post_type_label = serializers.SerializerMethodField(read_only=True)
    replies_count = serializers.SerializerMethodField(read_only=True)
    created_by_display = serializers.SerializerMethodField(read_only=True)
    created_by_deleted = serializers.SerializerMethodField(read_only=True)
    like_count = serializers.SerializerMethodField(read_only=True)
    is_liked = serializers.SerializerMethodField(read_only=True)

    @extend_schema_field(PostAttachmentSerializer(many=True))
    def get_attachments(self, obj):
        files = [item for item in obj.attachments.all() if item.tenant_id == obj.tenant_id]
        if obj.post_type in ("notice", "materials"):
            from apps.domains.community.services.attachment_urls import resource_file_in_scope

            files = [item for item in files if resource_file_in_scope(item)]
        return PostAttachmentSerializer(
            files, many=True, context={**self.context, "attachment_post_type": obj.post_type},
        ).data

    @extend_schema_field(PostMappingSerializer(many=True))
    def get_mappings(self, obj):
        mappings = obj.mappings.all()
        if obj.post_type in ("notice", "materials"):
            request = self.context.get("request")
            if request is not None:
                from apps.domains.community.services.resource_library import reader_node_ids

                if not hasattr(self, "_reader_nodes"):
                    self._reader_nodes = reader_node_ids(request)
                if self._reader_nodes is not None:
                    mappings = [link for link in mappings if link.node_id in self._reader_nodes]
        if obj.post_type in ("qna", "notice", "materials"):
            # A malformed legacy link must not disclose a different tenant's
            # lecture title on the mobile list, detail or author history.
            mappings = [
                link for link in mappings
                if link.node.tenant_id == obj.tenant_id and link.node.lecture.tenant_id == obj.tenant_id
                and (not link.node.session_id or link.node.session.lecture_id == link.node.lecture_id)
            ]
        return PostMappingSerializer(mappings, many=True, context=self.context).data

    def get_like_count(self, obj) -> int:
        n = getattr(obj, "like_count_anno", None)
        if n is not None:
            return n
        try:
            return obj.likes.count()
        except Exception:
            return 0

    def get_is_liked(self, obj) -> bool:
        annotated = getattr(obj, "is_liked_anno", None)
        if annotated is not None:
            return bool(annotated)
        # 2026-05-11 보안 리뷰 H1: 방어적 tenant_id 필터 추가.
        # 현 모델은 obj.likes(=related_name=likes)가 이미 FK 통해 obj의 tenant로 제약되지만,
        # 향후 모델 리팩토링에 견고하도록 명시적 tenant 필터를 둠.
        request = self.context.get("request") if hasattr(self, "context") else None
        user = getattr(request, "user", None) if request else None
        if not user or not getattr(user, "is_authenticated", False):
            return False
        try:
            return obj.likes.filter(user_id=user.id, tenant_id=getattr(obj, "tenant_id", None)).exists()
        except Exception:
            return False

    def get_post_type_label(self, obj) -> str | None:
        return obj.get_post_type_display() if getattr(obj, "post_type", None) else None

    def get_replies_count(self, obj) -> int:
        return getattr(obj, "replies_count", 0) if hasattr(obj, "replies_count") else 0

    def _is_created_by_deleted(self, obj):
        """학생 작성 글의 작성자 학생이 삭제되었는지 (hard-delete 또는 soft-delete).

        author_role='student'이면서 (FK NULL OR deleted_at 존재) → 삭제됨.
        author_role='staff'이거나 미설정이면 관리자/강사 글로 간주.
        """
        author_role = (getattr(obj, "author_role", None) or "").lower()
        created_by = getattr(obj, "created_by", None)
        if author_role == "student":
            if created_by is None:
                return True  # hard-delete
            return bool(getattr(created_by, "deleted_at", None))
        # staff/관리자 글: 삭제 개념 없음
        return False

    def get_created_by_deleted(self, obj) -> bool:
        return self._is_created_by_deleted(obj)

    def get_created_by_display(self, obj) -> str | None:
        if self._is_created_by_deleted(obj):
            return "삭제된 학생"
        # 1) author_display_name (관리자/학생 모두 저장)
        display = getattr(obj, "author_display_name", None)
        if display:
            return display
        # 2) Student FK
        created_by = getattr(obj, "created_by", None)
        if created_by:
            return getattr(created_by, "name", None)
        # 3) 관리자 글인데 이름 미저장 (레거시)
        return "관리자"

    class Meta:
        model = PostEntity
        fields = [
            "id",
            "tenant",
            "post_type",
            "post_type_label",
            "title",
            "content",
            "category_label",
            "support_kind",
            "created_by",
            "created_by_display",
            "created_by_deleted",
            "author_role",
            "is_urgent",
            "is_pinned",
            "status",
            "published_at",
            "created_at",
            "replies_count",
            "like_count",
            "is_liked",
            "mappings",
            "attachments",
            "meta",
        ]
        read_only_fields = ["tenant", "created_by", "meta", "support_kind"]


class PostTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PostTemplate
        fields = [
            "id",
            "name",
            "title",
            "content",
            "order",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
