from django.urls import path

from .push.reminder_views import SchoolReportReminderView, StudentReminderSelectionView, StudentReminderView
from .push.views import (
    PushNotificationConfigView,
    PushSubscribeView,
    PushUnsubscribeView,
    PlatformPushSubscribeView,
    PlatformPushUnsubscribeView,
    PlatformVapidPublicKeyView,
    VapidPublicKeyView,
)
from .views import NotificationSummaryView
from .assistant.notices import NoticeConfirm, NoticePreview
from .assistant.views import TeacherOpsAnalyzeView, TeacherOpsConfirmView, TeacherOpsExecutionStatusView, TeacherOpsPreviewView

urlpatterns = [
    # BFF
    path("assistant/notices/preview/", NoticePreview.as_view(), name="teacher-assistant-notice-preview"),
    path("assistant/notices/confirm/", NoticeConfirm.as_view(), name="teacher-assistant-notice-confirm"),
    path("notifications/summary/", NotificationSummaryView.as_view(), name="teacher-notification-summary"),
    path("ops-assistant/analyze/", TeacherOpsAnalyzeView.as_view(), name="teacher-ops-assistant-analyze"),
    path("ops-assistant/preview/", TeacherOpsPreviewView.as_view(), name="teacher-ops-assistant-preview"),
    path("ops-assistant/confirm/", TeacherOpsConfirmView.as_view(), name="teacher-ops-assistant-confirm"),
    path("ops-assistant/executions/<uuid:execution_id>/", TeacherOpsExecutionStatusView.as_view(), name="teacher-ops-assistant-status"),

    # Push
    path("push/homework/<int:target_id>/", StudentReminderView.as_view(kind="homework")),
    path("push/exam/<int:target_id>/", StudentReminderView.as_view(kind="exam")),
    path("push/exam/<int:target_id>/selection/", StudentReminderSelectionView.as_view(kind="exam")),
    path("push/homework/<int:target_id>/selection/", StudentReminderSelectionView.as_view(kind="homework")),
    path("push/survey/<int:target_id>/", StudentReminderView.as_view(kind="survey")),
    path("push/school-report/", SchoolReportReminderView.as_view()),
    path("push/subscribe/", PushSubscribeView.as_view(), name="teacher-push-subscribe"),
    path("push/unsubscribe/", PushUnsubscribeView.as_view(), name="teacher-push-unsubscribe"),
    path("push/vapid-key/", VapidPublicKeyView.as_view(), name="teacher-push-vapid-key"),
    path("push/config/", PushNotificationConfigView.as_view(), name="teacher-push-config"),
    path(
        "push/platform/subscribe/",
        PlatformPushSubscribeView.as_view(),
        name="platform-push-subscribe",
    ),
    path(
        "push/platform/unsubscribe/",
        PlatformPushUnsubscribeView.as_view(),
        name="platform-push-unsubscribe",
    ),
    path(
        "push/platform/vapid-key/",
        PlatformVapidPublicKeyView.as_view(),
        name="platform-push-vapid-key",
    ),
]
