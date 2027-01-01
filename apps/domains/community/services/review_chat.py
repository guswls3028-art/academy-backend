"""Private academy chat. Authorization is derived again for every poll and write."""
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Count, Max, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.learning_features import learning_features_enabled
from apps.core.models import TenantMembership
from apps.core.services.tenant_access import STAFF_ROLES
from apps.domains.community.models import CommunityUserBlock, ReviewChatMessage, ReviewChatRead, ReviewChatRoom
from apps.support.community.review_chat_access import active_enrollments, group_targets


PAGE_SIZE = 50
ROLE_LABEL = {"student": "학생", "parent": "학부모", "teacher": "강사", "staff": "교직원", "admin": "관리자", "owner": "원장"}


def active_members(tenant_id):
    return TenantMembership.objects.filter(
        tenant_id=tenant_id, is_active=True, user__is_active=True,
    ).filter(
        Q(role__in=STAFF_ROLES) | Q(
            role="parent", user__parent_profile__tenant_id=tenant_id,
            user__parent_profile__students__tenant_id=tenant_id,
            user__parent_profile__students__deleted_at__isnull=True,
        ) | Q(
            role="student", user__student_profile__tenant_id=tenant_id, user__student_profile__deleted_at__isnull=True,
        )
    ).distinct()


def actor(request):
    tenant = getattr(request, "tenant", None)
    if not learning_features_enabled(tenant):
        raise Http404
    member = active_members(tenant.pk).filter(user_id=request.user.pk).first()
    if not member:
        raise PermissionDenied("대화에 접근할 수 없습니다.")
    member.tenant = tenant
    return member


def name_of(member):
    user = member.user
    attr = {"student": "student_profile", "parent": "parent_profile"}.get(member.role, "staff_profile")
    profile = getattr(user, attr, None)
    if profile and profile.tenant_id == member.tenant_id and profile.name:
        return profile.name
    return user.name or user.get_full_name().strip() or ROLE_LABEL.get(member.role, "참여자")


def with_people(query, prefix=""):
    return query.select_related(prefix + "user__student_profile", prefix + "user__staff_profile", prefix + "user__parent_profile")


def student_direct_recipients(me, *, lock=False):
    """None keeps normal contacts. An absent or ambiguous owner permits no student DMs."""
    if me.role != "student" or not jsw_enabled(me.tenant):
        return None
    owners = TenantMembership.objects.filter(
        tenant_id=me.tenant_id, role="owner", is_active=True, user__is_active=True,
    )
    if lock:
        owners = owners.select_for_update()
    ids = list(owners.values_list("pk", flat=True)[:2])
    return ids if len(ids) == 1 else []


def readable_peers(me):
    qs = active_members(me.tenant_id).exclude(pk=me.pk)
    return qs.filter(role__in=STAFF_ROLES) if me.role in {"student", "parent"} else qs


def contact_members(me, recipients):
    qs = readable_peers(me)
    if recipients is not None:
        return qs.filter(role="owner", pk__in=recipients)
    return qs


def contacts(me, query):
    qs = contact_members(me, student_direct_recipients(me))
    audience = query.get("audience")
    if audience == "staff":
        qs = qs.filter(role__in=STAFF_ROLES)
    if audience in {"student", "parent"}:
        qs = qs.filter(role=audience)
    if "lecture_id" in query:
        students = active_enrollments(me.tenant_id).filter(lecture_id=query["lecture_id"])
        if audience == "parent":
            qs = qs.filter(user_id__in=students.filter(student__parent__tenant_id=me.tenant_id).values("student__parent__user_id"))
        else:
            qs = qs.filter(role="student", user_id__in=students.values("student__user_id"))
    if q := query.get("q"):
        qs = qs.filter(
            Q(user__name__icontains=q) | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
            | Q(role="student", user__student_profile__tenant_id=me.tenant_id, user__student_profile__name__icontains=q)
            | Q(role="parent", user__parent_profile__tenant_id=me.tenant_id, user__parent_profile__name__icontains=q)
            | Q(role__in=STAFF_ROLES, user__staff_profile__tenant_id=me.tenant_id, user__staff_profile__name__icontains=q)
        )
    offset = query.get("offset", 0)
    rows = list(with_people(qs).order_by("pk")[offset:offset + PAGE_SIZE + 1])
    return {"contacts": [{"member_id": m.pk, "role": m.role, "name": name_of(m)} for m in rows[:PAGE_SIZE]],
            "has_more": len(rows) > PAGE_SIZE}


@dataclass(frozen=True)
class Destination:
    key: str
    kind: str
    title: str
    lecture_id: int | None = None
    section_id: int | None = None
    peer_role: str | None = None

    def group_identity(self):
        return dict(first=None, second=None, section_id=self.section_id,
                    lecture_id=self.lecture_id if self.kind == "lecture" else None)


def groups(me, key=None):
    if me.role == "parent":
        return {}
    lectures, sections = group_targets(me)
    result = {}
    if me.role in STAFF_ROLES and key in (None, "staff"):
        result["staff"] = Destination("staff", "staff", "교직원 전체방")
    if key:
        kind, _, number = key.partition("-")
        if (kind not in ("lecture", "section") or not number.isascii() or not number.isdigit()
                or len(number) > 19 or int(number) > 2**63 - 1):
            return result
        if kind == "lecture":
            lectures, sections = lectures.filter(pk=int(number)), sections.none()
        else:
            lectures, sections = lectures.none(), sections.filter(pk=int(number))
    for pk, title in lectures.values_list("pk", "title"):
        k = f"lecture-{pk}"
        result[k] = Destination(k, "lecture", f"{title} 전체방", pk)
    for pk, label, lecture_id, title in sections.values_list("pk", "label", "lecture_id", "lecture__title"):
        k = f"section-{pk}"
        result[k] = Destination(k, "section", f"{title} {label}반", lecture_id, pk)
    return result


def direct_rooms(me):
    eligible = readable_peers(me).values("pk")
    qs = ReviewChatRoom.objects.filter(
        Q(first=me, second_id__in=eligible) | Q(second=me, first_id__in=eligible),
        tenant_id=me.tenant_id, lecture__isnull=True, section__isnull=True,
    )
    return with_people(with_people(qs, "first__"), "second__")


def direct_target(me, room):
    peer = room.second if room.first_id == me.id else room.first
    return Destination(room.key, "direct", name_of(peer), peer_role=peer.role)


def room_lookup(me, key, *, create=False):
    if key.startswith("direct-"):
        allowed = direct_rooms(me).select_related(None)
        if create:
            allowed = allowed.select_for_update()
        room = allowed.filter(key=key).first()
        if not room:
            raise Http404
        return room
    target = groups(me, key).get(key)
    if target is None:
        raise Http404
    identity = dict(tenant_id=me.tenant_id, key=key, **target.group_identity())
    if create:
        return ReviewChatRoom.objects.select_for_update().get_or_create(**identity)[0]
    return ReviewChatRoom.objects.filter(**identity).first()


def message_row(me, message):
    return {"id": message.pk, "body": message.body, "sender_name": name_of(message.sender),
            "sender_role": message.sender.role, "mine": message.sender_id == me.pk, "created_at": message.created_at}


def messages_for(me):
    return ReviewChatMessage.objects.filter(room__tenant_id=me.tenant_id, sender__tenant_id=me.tenant_id)


def peer_id(me, room):
    return room.second_id if room.first_id == me.pk else room.first_id


def summaries(me, targets, rooms, recipients):
    by_room = {room.pk: room.key for room in rooms}
    messages = messages_for(me).filter(room_id__in=by_room)
    latest_ids = messages.order_by().values("room_id").annotate(last=Max("id")).values("last")
    latest = {by_room[msg.room_id]: message_row(me, msg) for msg in with_people(messages.filter(pk__in=latest_ids), "sender__")}
    cursor = ReviewChatRead.objects.filter(room_id=OuterRef("room_id"), member=me).values("last_read_id")[:1]
    unread = messages.exclude(sender=me).filter(pk__gt=Coalesce(Subquery(cursor), Value(0)))
    counts = {by_room[r["room_id"]]: r["n"] for r in unread.values("room_id").annotate(n=Count("id"))}
    rows = [{"id": t.key, "kind": t.kind, "title": t.title, "lecture_id": t.lecture_id,
             "peer_role": t.peer_role, "last_message": latest.get(t.key), "unread_count": counts.get(t.key, 0)}
            for t in targets]
    if recipients is not None:
        writable = {r.key for r in rooms if r.first_id and peer_id(me, r) in recipients}
        for row in rows:
            row["can_send"] = row["id"] in writable
    return rows


def list_rooms(me):
    targets = groups(me)
    existing = []
    for room in ReviewChatRoom.objects.filter(tenant_id=me.tenant_id, key__in=targets, first=None, second=None):
        target = targets[room.key]
        if (room.section_id == target.section_id
                and room.lecture_id == (target.lecture_id if target.kind == "lecture" else None)):
            existing.append(room)
    for room in direct_rooms(me):
        targets[room.key] = direct_target(me, room)
        existing.append(room)
    recipients = student_direct_recipients(me)
    if recipients and chat_blocked(me):
        recipients = []
    rows = summaries(me, targets.values(), existing, recipients)
    return sorted(rows, key=lambda row: (-(row["last_message"] or {}).get("id", 0), row["title"], row["id"]))


def chat_blocked(me):
    return CommunityUserBlock.objects.filter(tenant_id=me.tenant_id, user_id=me.user_id).exists()


def require_chat_write(me):
    if chat_blocked(me):
        raise PermissionDenied("커뮤니티 이용이 제한되어 메시지를 보낼 수 없습니다.")


@transaction.atomic
def open_direct(me, ids):
    require_chat_write(me)
    if len(set(ids)) != len(ids):
        raise ValidationError("중복된 대화 상대입니다.")
    recipients = student_direct_recipients(me, lock=True)
    peers = with_people(contact_members(me, recipients)).in_bulk(ids)
    if len(peers) != len(ids):
        raise Http404
    pairs = {}
    for pk in sorted(ids):
        first, second = sorted((me.pk, pk))
        key = f"direct-{first}-{second}"
        room, _ = ReviewChatRoom.objects.get_or_create(
            tenant_id=me.tenant_id, key=key, first_id=first, second_id=second, lecture=None, section=None,
        )
        peer = peers[pk]
        pairs[pk] = (Destination(key, "direct", name_of(peer), peer_role=peer.role), room)
    return summaries(me, [pairs[pk][0] for pk in ids], [pair[1] for pair in pairs.values()], recipients)


def history(me, key, before=None):
    room = room_lookup(me, key)
    qs = messages_for(me).filter(room=room)
    if before is not None:
        qs = qs.filter(pk__lt=before)
    rows = list(with_people(qs, "sender__").order_by("-pk")[:PAGE_SIZE + 1])
    return {"messages": [message_row(me, m) for m in reversed(rows[:PAGE_SIZE])], "has_more": len(rows) > PAGE_SIZE}


class RetryConflict(APIException):
    status_code = 409
    default_detail = "같은 전송 번호로 다른 내용이 이미 저장되었습니다."


@transaction.atomic
def send(me, key, client_id, body):
    require_chat_write(me)
    # Lock before assigning an ID so a read cursor cannot skip a later commit from this room.
    room = room_lookup(me, key, create=True)
    recipients = student_direct_recipients(me, lock=True)
    if recipients is not None and (not room.first_id or peer_id(me, room) not in recipients):
        raise PermissionDenied("메시지는 정성원 선생님과의 1:1 대화에서만 보낼 수 있습니다.")
    message, created = ReviewChatMessage.objects.get_or_create(
        room=room, sender=me, client_id=client_id, defaults={"body": body},
    )
    if message.body != body:
        raise RetryConflict()
    if created and me.role in STAFF_ROLES and key != "staff":
        if jsw_enabled(me.tenant):
            from apps.support.teacher_app.student_push import queue_chat_pushes

            queue_chat_pushes(message, me, room)
    return message_row(me, message), created


@transaction.atomic
def read(me, key, message_id):
    room = room_lookup(me, key)
    if not room or not messages_for(me).filter(room=room, pk=message_id).exists():
        raise Http404
    cursor, _ = ReviewChatRead.objects.get_or_create(room=room, member=me)
    ReviewChatRead.objects.filter(pk=cursor.pk, last_read_id__lt=message_id).update(last_read_id=message_id)
    cursor.refresh_from_db(fields=["last_read_id"])
    return {"last_read_id": cursor.last_read_id}
