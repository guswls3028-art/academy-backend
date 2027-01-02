from typing import Optional

from django.db.models import Prefetch, QuerySet, Q, Count, Exists, F, OuterRef
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.domains.community.models import (
    PostAttachment,
    PostEntity,
    PostLike,
    PostMapping,
    PostReply,
    ScopeNode,
    platform_support_q,
)


# 삭제된 학생 게시물 제외 필터: created_by가 NULL(선생님/영구삭제)이거나 활성 학생만 포함
_EXCLUDE_DELETED_AUTHOR = Q(created_by__isnull=True) | Q(created_by__deleted_at__isnull=True)


def _base_queryset(qs: QuerySet) -> QuerySet:
    """공통 prefetch/annotate — replies_count, like_count, mappings, attachments, created_by.

    2026-05-11: like_count annotation 추가(N+1 제거). E2E latency 706ms 측정 후 최적화.
    is_liked는 user 의존이라 serializer context에서 단건 조회(글 상세 path 한정 — N 영향 X).
    """
    return (
        qs
        .annotate(
            replies_count=Count("replies", filter=Q(replies__trash__isnull=True), distinct=True),
            like_count_anno=Count("likes", distinct=True),
        )
        .select_related("created_by")
        .prefetch_related(
            Prefetch(
                "mappings",
                queryset=PostMapping.objects.select_related("node", "node__lecture", "node__session"),
            ),
            "attachments",
        )
    )


def _exclude_platform_support(qs: QuerySet) -> QuerySet:
    """일반 커뮤니티/게시판 목록에서 비공개 개발자 문의를 제외."""
    return qs.exclude(platform_support_q())


def count_published_student_questions(tenant) -> int:
    """Count published student questions across all dates without loading private post data."""
    now = timezone.now()
    posts = PostEntity.objects.filter(
        Q(published_at__isnull=True) | Q(published_at__lte=now),
        tenant=tenant,
        post_type="qna",
        status="published",
        created_at__lte=now,
        author_role="student",
        created_by__tenant=tenant,
        created_by__deleted_at__isnull=True,
    )
    return _exclude_platform_support(posts).count()


def get_pending_post_counts(tenant, *, include_staff_qna: bool = True) -> dict[str, int]:
    """Count actionable published questions/counsel without fetching a page of bodies."""
    posts = _exclude_platform_support(PostEntity.objects.filter(tenant=tenant, status="published"))
    posts = posts.filter(_EXCLUDE_DELETED_AUTHOR).filter(
        Q(created_by__isnull=True) | Q(created_by__tenant=tenant),
    ).annotate(
        _has_reply=Exists(PostReply.objects.filter(post_id=OuterRef("pk"), tenant=tenant)),
    ).filter(_has_reply=False)
    if not include_staff_qna:
        posts = posts.exclude(author_role="staff")
    return posts.aggregate(
        qna_pending=Count("id", filter=Q(post_type="qna")),
        counsel_pending=Count("id", filter=Q(post_type="counsel") & ~Q(author_role="staff") & ~Q(category_label="teacher_internal_memo")),
    )


def get_empty_post_queryset() -> QuerySet:
    """tenant 없을 때 등 빈 목록용."""
    return PostEntity.objects.none()


def get_post_by_id(tenant, post_id: int):
    """단건 조회. mappings prefetch, replies_count 포함. 없으면 None."""
    return _base_queryset(PostEntity.objects.filter(tenant=tenant, id=post_id)).first()


def get_all_posts_for_tenant(tenant, *, include_unpublished: bool = False) -> QuerySet:
    """tenant 전체 Post 목록 (node_id 없을 때 list용). replies_count, N+1 방지."""
    qs = PostEntity.objects.filter(tenant=tenant)
    if not include_unpublished:
        qs = qs.filter(status="published")
    return _base_queryset(
        _exclude_platform_support(qs).filter(_EXCLUDE_DELETED_AUTHOR)
    ).order_by("-created_at")


def get_posts_for_node(
    tenant,
    node_id: int,
    *,
    include_inherited: bool = True,
    include_unpublished: bool = False,
) -> QuerySet:
    """
    SESSION: 해당 SESSION + (include_inherited 시) 상위 COURSE 노드에 매핑된 Post.
    COURSE: 해당 COURSE + (include_inherited 시) 하위 SESSION 노드에 매핑된 Post.
    N+1 방지: select_related / prefetch_related.
    """
    node = (
        ScopeNode.objects.filter(id=node_id, tenant=tenant)
        .select_related("lecture", "session", "parent")
        .first()
    )
    if not node:
        return PostEntity.objects.none()

    if include_inherited:
        if node.level == ScopeNode.Level.SESSION:
            scope_node_ids = [node.id]
            if node.parent_id:
                scope_node_ids.append(node.parent_id)
        else:
            scope_node_ids = list(
                ScopeNode.objects.filter(tenant=tenant)
                .filter(Q(id=node.id) | Q(parent_id=node.id))
                .values_list("id", flat=True)
            )
    else:
        scope_node_ids = [node.id]

    post_ids = (
        PostMapping.objects.filter(node_id__in=scope_node_ids)
        .values_list("post_id", flat=True)
        .distinct()
    )
    qs = PostEntity.objects.filter(id__in=post_ids, tenant=tenant)
    if not include_unpublished:
        qs = qs.filter(status="published")
    return _base_queryset(
        _exclude_platform_support(qs).filter(_EXCLUDE_DELETED_AUTHOR)
    ).order_by("-created_at")


def get_admin_post_list(
    tenant,
    *,
    viewer_id: int,
    post_type: Optional[str] = None,
    lecture_id: Optional[int] = None,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    qna_filter: Optional[str] = None,
    routing=None,
    assignment: str = "all",
) -> tuple[QuerySet, int, dict[str, int] | None]:
    """Return one staff page, its matching total and optional pre-search Q&A counts."""
    qs = _exclude_platform_support(PostEntity.objects.filter(tenant=tenant)).filter(
        _EXCLUDE_DELETED_AUTHOR, Q(created_by__isnull=True) | Q(created_by__tenant=tenant),
    )
    mappings = PostMapping.objects.filter(node__tenant=tenant, node__lecture__tenant=tenant).filter(
        Q(node__session__isnull=True) | Q(node__session__lecture_id=F("node__lecture_id")),
    )
    if post_type:
        qs = qs.filter(post_type=post_type)
    if routing:
        qs = routing.scoped(qs, assignment)
    if lecture_id is not None:
        lecture_match = Exists(mappings.filter(post_id=OuterRef("pk"), node__lecture_id=lecture_id))
        if routing:
            lecture_match |= Q(qna_eligible=True, qna_course_id=lecture_id)
        qs = qs.filter(lecture_match)
    replies = PostReply.objects.filter(tenant=tenant, post_id=OuterRef("pk"))
    qna_counts = None
    if qna_filter is not None:
        has_reply = Exists(replies)
        qna_counts = qs.aggregate(all=Count("pk"), resolved=Count("pk", filter=has_reply))
        qna_counts["pending"] = qna_counts["all"] - qna_counts["resolved"]
        if qna_filter != "all":
            qs = qs.filter(has_reply if qna_filter == "resolved" else ~has_reply)

    q = (q or "").strip()[:100]
    if q:
        matches = (
            Q(title__icontains=q)
            | Q(content__icontains=q)
            | Q(author_display_name__icontains=q)
            | Q(category_label__icontains=q)
        )
        if qna_filter is not None:
            matching_lectures = mappings.filter(
                Q(node__lecture__title__icontains=q) | Q(node__lecture__name__icontains=q),
                post_id=OuterRef("pk"),
            )
            matches |= Q(created_by__name__icontains=q) | Exists(matching_lectures)
            if routing:
                matches |= Q(qna_eligible=True, qna_context__enrollment__lecture__title__icontains=q)
        qs = qs.filter(matches)
    total = qna_counts[qna_filter] if qna_counts is not None and not q else qs.count()
    offset = (page - 1) * page_size
    # Count each relation independently: joining replies and likes multiplies rows.
    likes = PostLike.objects.filter(tenant=tenant, post_id=OuterRef("pk"))

    def count_by_post(related):
        return Coalesce(related.order_by().values("post_id").annotate(n=Count("pk")).values("n"), 0)

    page_qs = qs.order_by("-created_at", "-pk").select_related("created_by").annotate(
        replies_count=count_by_post(replies),
        like_count_anno=count_by_post(likes),
        is_liked_anno=Exists(likes.filter(user_id=viewer_id)),
    ).prefetch_related(
        Prefetch("mappings", queryset=mappings.select_related("node__lecture", "node__session")),
        Prefetch("attachments", queryset=PostAttachment.objects.filter(tenant=tenant)),
    )
    return page_qs[offset : offset + page_size], total, qna_counts


def get_post_counts_by_node(tenant, post_type: str, *, visible_node_ids: set[int] | None = None) -> dict:
    """post_type별 트리 카운트 — 클라이언트가 500건 페치할 필요 없게 단일 집계.

    반환:
      {
        "total": 전체 글 수,
        "by_node_id": {scope_node_id: count},
        "by_lecture_id": {lecture_id: distinct post count},
        "global_count": mapping 없는(전체 대상) 글 수,
      }
    """
    qs = (
        _exclude_platform_support(
            PostEntity.objects.filter(
                tenant=tenant,
                post_type=post_type,
                status="published",
            )
        )
        .filter(_EXCLUDE_DELETED_AUTHOR)
    )
    if visible_node_ids is not None:
        qs = qs.filter(Q(mappings__isnull=True) | Q(mappings__node_id__in=visible_node_ids)).distinct()
    total = qs.count()
    global_count = qs.filter(mappings__isnull=True).distinct().count()

    node_counts_qs = PostMapping.objects.filter(post__in=qs, post__tenant=tenant)
    if visible_node_ids is not None:
        node_counts_qs = node_counts_qs.filter(node_id__in=visible_node_ids)
    node_counts = node_counts_qs.values("node_id").annotate(c=Count("post_id", distinct=True))
    by_node_id = {row["node_id"]: row["c"] for row in node_counts}

    lecture_counts_qs = PostMapping.objects.filter(post__in=qs, post__tenant=tenant)
    if visible_node_ids is not None:
        lecture_counts_qs = lecture_counts_qs.filter(node_id__in=visible_node_ids)
    lecture_counts = lecture_counts_qs.values("node__lecture_id").annotate(c=Count("post_id", distinct=True))
    by_lecture_id = {
        row["node__lecture_id"]: row["c"]
        for row in lecture_counts
        if row["node__lecture_id"] is not None
    }

    return {
        "total": total,
        "by_node_id": by_node_id,
        "by_lecture_id": by_lecture_id,
        "global_count": global_count,
    }


def get_posts_by_type_for_tenant(tenant, post_type: str, *, include_unpublished: bool = False) -> QuerySet:
    """테넌트의 특정 post_type 게시물 목록. 학생앱 공용."""
    qs = PostEntity.objects.filter(tenant=tenant, post_type=post_type)
    if not include_unpublished:
        qs = qs.filter(status="published")
    return _base_queryset(
        _exclude_platform_support(qs).filter(_EXCLUDE_DELETED_AUTHOR)
    ).order_by("-created_at")


def get_notice_posts_for_tenant(tenant, *, include_unpublished: bool = False) -> QuerySet:
    """테넌트의 공지 게시물 목록 (post_type='notice')."""
    return get_posts_by_type_for_tenant(tenant, "notice", include_unpublished=include_unpublished)
