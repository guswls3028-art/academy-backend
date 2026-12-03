"""Resolve the approved delivery channel and template for regular-class guides."""

import os

from django.conf import settings
from apps.domains.messaging.alimtalk_content_builders import get_unified_for_category
from apps.domains.messaging.policy import (
    get_owner_tenant_id,
    is_event_dry_run,
    is_messaging_disabled,
    is_messaging_restricted,
    is_messaging_runtime_held,
    resolve_kakao_channel,
)
from apps.domains.messaging.tenant_channels import TenantAlimtalkRouteError, resolve_alimtalk_delivery_route


def guide_envelope(tenant, category, expected_type, trigger):
    kind, template_id = get_unified_for_category(category)
    host = tenant.domains.filter(is_primary=True, is_active=True).values_list("host", flat=True).first()
    reason = ""
    route_key = []
    mock_delivery = (
        tenant.code.startswith("qa-")
        and os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
        and os.environ.get("SOLAPI_MOCK", "").lower() == "true"
        and settings.SOLAPI_KAKAO_PF_ID == "development-mock-pfid"
        and settings.MESSAGING_SQS_QUEUE_NAME == "academy-v1-development-messaging-queue"
    )
    if (
        is_messaging_disabled(tenant.pk)
        or is_messaging_restricted(tenant.pk)
        or is_messaging_runtime_held(get_owner_tenant_id())
        or is_event_dry_run(trigger)
    ):
        reason = "학원의 알림톡 발송 설정을 확인해 주세요."
    elif (
        kind != expected_type
        or not template_id
        or not host
        or not (mock_delivery or all((settings.SOLAPI_API_KEY, settings.SOLAPI_API_SECRET, settings.SOLAPI_SENDER)))
    ):
        reason = "승인된 알림톡 또는 학원 발신 설정이 준비되지 않았습니다."
    else:
        try:
            route = resolve_alimtalk_delivery_route(
                source_tenant_id=tenant.pk,
                common_channel_id=resolve_kakao_channel(get_owner_tenant_id())["pf_id"],
                common_template_id=template_id,
            )
            route_key = [route.channel_id, route.template_id]
        except TenantAlimtalkRouteError:
            reason = "승인된 알림톡 채널 연결을 확인해 주세요."
    return template_id, (f"https://{host}" if host else ""), route_key, reason
