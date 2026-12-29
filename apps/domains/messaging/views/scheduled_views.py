"""
예약 발송 조회/취소 뷰.
"""

from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api.common.query_params import parse_query_int
from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.messaging.models import ScheduledNotification
from apps.domains.messaging.policy import CLINIC_NOTIFICATION_TRIGGERS
from apps.domains.messaging.serializers import ScheduledNotificationSerializer
from apps.domains.messaging.scheduled import cancel_locked_notification


class ScheduledNotificationListView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def get(self, request):
        page = parse_query_int(request.query_params, "page", default=1, min_value=1)
        page_size = min(
            parse_query_int(
                request.query_params,
                "page_size",
                default=30,
                min_value=1,
            ),
            100,
        )
        offset = (page - 1) * page_size
        status_filter = (request.query_params.get("status") or "").strip().lower()

        qs = ScheduledNotification.objects.filter(tenant=request.tenant)
        if (request.query_params.get("scope") or "").strip().lower() == "clinic":
            qs = qs.filter(trigger__in=CLINIC_NOTIFICATION_TRIGGERS)
        valid_statuses = {choice[0] for choice in ScheduledNotification.Status.choices}
        if status_filter in valid_statuses:
            qs = qs.filter(status=status_filter)
        qs = qs.order_by("send_at", "id")

        count = qs.count()
        items = qs[offset : offset + page_size]
        return Response({
            "results": ScheduledNotificationSerializer(items, many=True).data,
            "count": count,
        })


class ScheduledNotificationCancelView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @transaction.atomic
    def post(self, request, pk: int):
        locked = ScheduledNotification.objects.select_for_update().filter(tenant=request.tenant)
        notification = locked.filter(pk=pk).first()
        if not notification:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if notification.status != ScheduledNotification.Status.PENDING:
            return Response(
                {"detail": "대기 중인 예약 발송만 취소할 수 있습니다."},
                status=status.HTTP_409_CONFLICT,
            )

        cancel_locked_notification(notification, "")
        if notification.origin_type != "messaging_observer":
            for copy in locked.filter(
                origin_type="messaging_observer", origin_id=f"outbox:{pk}",
                status=ScheduledNotification.Status.PENDING,
            ).order_by("id"):
                cancel_locked_notification(copy, "observer_delivery_changed")
        return Response(ScheduledNotificationSerializer(notification).data)
