"""Q&A trash retains original rows, attachment ownership and notification history."""

from django.db import transaction
from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from apps.core.services.tenant_access import user_has_active_staff_access
from apps.domains.community.models import PostAttachment, PostEntity, PostReply, QnaTrashEntry
from apps.support.community.post_dependencies import get_request_student, get_request_student_for_write


class TrashConflict(APIException):
    status_code = 409

    def __init__(self, detail, code="qna_trash_changed"):
        super().__init__({"code": code, "detail": detail})


def _student_id(request, *, write=False):
    student = get_request_student_for_write(request) if write else get_request_student(request)
    if not student or student.tenant_id != request.tenant.pk:
        raise PermissionDenied()
    return student.pk


def move_to_trash(request, post, reply=None):
    """Caller owns the question row lock, also used by uploads, edits and replies."""
    tenant = request.tenant
    if post.tenant_id != tenant.pk or post.post_type != "qna" or post.support_kind or post.trash_id:
        raise NotFound()
    if post.created_by_id is None and post.author_role != "staff":
        raise NotFound()
    if post.created_by_id and (
        post.created_by.tenant_id != tenant.pk or post.created_by.deleted_at is not None
    ):
        raise NotFound()
    staff = user_has_active_staff_access(request.user, tenant)
    if not staff:
        student_id = _student_id(request, write=True)
        if post.created_by_id != student_id or (reply and reply.created_by_id != student_id):
            raise PermissionDenied()
    rows = PostReply.objects.filter(post=post, tenant=tenant)
    if reply:
        if reply.post_id != post.pk or reply.tenant_id != tenant.pk or reply.trash_id:
            raise NotFound()
        rows = rows.filter(Q(pk=reply.pk) | Q(parent_reply=reply))
    elif "expected_reply_version" in request.query_params:
        # Restoring an older reply can change the visible set without changing count or max ID.
        current = "ids:" + ",".join(str(pk) for pk in rows.order_by("pk").values_list("pk", flat=True))
        if request.query_params["expected_reply_version"] != current:
            raise TrashConflict("답변이 변경되었습니다. 최신 답변을 확인해 주세요.", "qna_replies_changed")

    entry = QnaTrashEntry.objects.create(
        tenant=tenant, post=post, reply=reply, deleted_by=request.user, by_staff=staff,
    )
    # Leave previously deleted answers in their own batch, including nested replies.
    changed = rows.update(trash=entry)
    if reply is None:
        changed = PostEntity.objects.filter(tenant=tenant, pk=post.pk).update(trash=entry)
    if not changed:
        raise TrashConflict("이미 삭제된 항목입니다. 목록을 새로고침해 주세요.")


def _entries(request, *, write=False):
    tenant = request.tenant
    entries = QnaTrashEntry.objects.filter(
        tenant=tenant, post__tenant=tenant, post__post_type="qna", post__support_kind__isnull=True,
        post__created_by__deleted_at__isnull=True,
    ).filter(Q(post__created_by__tenant=tenant) | Q(post__created_by__isnull=True, post__author_role="staff"))
    if user_has_active_staff_access(request.user, tenant):
        return entries.filter(by_staff=True)
    return entries.filter(
        by_staff=False, deleted_by=request.user, post__created_by_id=_student_id(request, write=write),
    )


def _restorable(entries):
    question = Q(reply__isnull=True, post__trash_id=F("pk"))
    answer = Q(
        post__trash__isnull=True, reply__tenant_id=F("tenant_id"),
        reply__post_id=F("post_id"), reply__trash_id=F("pk"),
    ) & (Q(reply__parent_reply__isnull=True) | Q(
        reply__parent_reply__tenant_id=F("tenant_id"), reply__parent_reply__post_id=F("post_id"),
        reply__parent_reply__trash__isnull=True,
    ))
    return entries.filter(question | answer, restored_at__isnull=True)


def list_trash(request, page, page_size):
    entries = _restorable(_entries(request)).order_by("-pk")
    count = entries.count()
    start = (page - 1) * page_size
    items = list(entries.select_related("post", "reply")[start:start + page_size])
    if not items:
        return {"count": count, "results": []}

    # Two bounded grouped reads, never sign or expose private object URLs in the trash.
    files = dict(PostAttachment.objects.filter(
        tenant=request.tenant, post_id__in=[row.post_id for row in items if row.reply_id is None],
    ).order_by().values_list("post_id").annotate(total=Count("id")))
    replies = {
        row["trash_id"]: row for row in PostReply.all_objects.filter(
            tenant=request.tenant, trash_id__in=[e.pk for e in items], post_id=F("trash__post_id"),
        ).order_by().values("trash_id").annotate(total=Count("pk", distinct=True), photos=Count("attachments"))
    }
    results = []
    for entry in items:
        counts = replies.get(entry.pk, {})
        answer = entry.reply_id is not None
        results.append({
            "id": entry.pk, "kind": "reply" if answer else "question",
            "post_id": entry.post_id, "reply_id": entry.reply_id,
            "title": entry.post.title, "preview": (entry.reply if answer else entry.post).content[:160],
            "deleted_at": entry.deleted_at,
            "attachment_count": counts.get("photos", 0) + (0 if answer else files.get(entry.post_id, 0)),
            "reply_count": max(0, counts.get("total", 0) - int(answer)),
        })
    return {"count": count, "results": results}


@transaction.atomic
def restore(request, entry_id):
    # Resolve scope before locking. Re-check the specific deletion after any concurrent
    # delete/restore has committed. A stale retry cannot undo a later deletion.
    entries = _entries(request, write=True)
    post_id = get_object_or_404(entries.values("post_id"), pk=entry_id)["post_id"]
    post = get_object_or_404(
        PostEntity.all_objects.select_for_update(), tenant=request.tenant, pk=post_id, post_type="qna",
    )
    entry = get_object_or_404(entries, pk=entry_id, post=post)
    if entry.restored_at:
        if post.trash_id or (entry.reply_id and not PostReply.objects.filter(
            tenant=request.tenant, post=post, pk=entry.reply_id,
        ).exists()):
            raise TrashConflict("다시 삭제된 항목입니다. 휴지통을 새로고침해 주세요.")
    else:
        if not _restorable(entries).filter(pk=entry.pk).exists():
            raise TrashConflict("먼저 삭제된 질문이나 상위 답변을 복구해 주세요.")
        if entry.reply_id is None:
            PostEntity.all_objects.filter(tenant=request.tenant, pk=post.pk, trash=entry).update(trash=None)
        PostReply.all_objects.filter(tenant=request.tenant, post=post, trash=entry).update(trash=None)
        entry.restored_at = timezone.now()
        entry.restored_by = request.user
        entry.save(update_fields=["restored_at", "restored_by"])
    return {"post_id": entry.post_id, "reply_id": entry.reply_id}
