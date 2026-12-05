"""Delete only the selected student memberships' review chats before raw account cleanup."""
from django.db.models import Q

from apps.core.models import TenantMembership
from apps.domains.community.models import ReviewChatMessage, ReviewChatRead, ReviewChatRoom


def remove_review_chat_for_students(tenant_id, user_ids):
    members = list(TenantMembership.objects.select_for_update().filter(
        tenant_id=tenant_id, user_id__in=user_ids, role="student",
    ).order_by("pk").values_list("pk", flat=True))
    if not members:
        return
    direct = ReviewChatRoom.objects.filter(Q(first_id__in=members) | Q(second_id__in=members))
    sent = ReviewChatMessage.objects.filter(sender_id__in=members)
    read = ReviewChatRead.objects.filter(member_id__in=members)
    group_ids = list(sent.filter(room__first=None, room__second=None).values_list("room_id", flat=True).distinct())
    groups = ReviewChatRoom.objects.filter(tenant_id=tenant_id, pk__in=group_ids)
    # A room belongs to both participants. A corrupt cross-tenant edge must not cascade into another academy.
    if (direct.exclude(tenant_id=tenant_id, first__tenant_id=tenant_id, second__tenant_id=tenant_id,
                       lecture=None, section=None).exists()
            or sent.exclude(room__tenant_id=tenant_id).exists() or read.exclude(room__tenant_id=tenant_id).exists()
            or ReviewChatMessage.objects.filter(room__in=direct).exclude(sender__tenant_id=tenant_id).exists()
            or ReviewChatRead.objects.filter(room__in=direct | groups).exclude(member__tenant_id=tenant_id).exists()
            or groups.filter(lecture__isnull=False).exclude(lecture__tenant_id=tenant_id).exists()
            or groups.filter(section__isnull=False).exclude(section__tenant_id=tenant_id, section__lecture__tenant_id=tenant_id).exists()):
        from apps.domains.students.services.lifecycle import StudentLifecycleError
        raise StudentLifecycleError("cross_tenant_reference", "개발 대화와 학생 멤버십의 학원이 일치하지 않습니다.")
    # Keep the same room lock order as message writes while pruning newly emptied scopes.
    list(groups.select_for_update().order_by("pk").values_list("pk", flat=True))
    sent.delete()
    read.delete()
    direct.delete()
    groups.filter(messages__isnull=True).delete()
