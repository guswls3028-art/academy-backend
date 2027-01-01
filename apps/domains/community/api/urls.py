from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views.counsel_slots import CounselSlotViewSet
from .views.qna_assignments import QnaAssignmentDirectoryView, QnaStudentLecturesView
from .views.resources import (
    ResourceActivityView, ResourceFolderDetailView, ResourceFolderView, ResourceLibraryView,
    ResourceOpenView, ResourceReadView, ResourceSettingsView,
)
from .views.review_chat import (
    ReviewChatSettingsView, ReviewChatRoomsView, ReviewChatContactsView, ReviewChatDirectView, ReviewChatMessagesView, ReviewChatReadView,
)
from .views import (
    PostViewSet, AdminPostViewSet, AdminReportsViewSet, CommunityStatsView, CommunityUserBlockView, ScopeNodeViewSet, PostTemplateViewSet,
    PlatformInboxListView, PlatformInboxReplyView,
    PlatformInboxAttachmentDownloadView,
    PlatformInboxLeadDetailView, PlatformInboxIncidentDetailView,
    CommunityNotificationListView, CommunityNotificationUnreadCountView,
    CommunityNotificationReadView, CommunityNotificationMarkAllReadView,
    LandingPublicPostsView,
    SupportTicketListCreateView,
)

router = DefaultRouter()
router.register("counsel-slots", CounselSlotViewSet, basename="community-counsel-slots")
router.register("posts", PostViewSet, basename="community-post")
router.register("scope-nodes", ScopeNodeViewSet, basename="community-scope-node")
router.register("post-templates", PostTemplateViewSet, basename="community-post-template")

admin_router = DefaultRouter()
admin_router.register("posts", AdminPostViewSet, basename="community-admin-post")
admin_router.register("reports", AdminReportsViewSet, basename="community-admin-report")

urlpatterns = [
    path("resource-folders/", ResourceFolderView.as_view(), name="community-resource-folders"),
    path("resource-folders/<int:folder_id>/", ResourceFolderDetailView.as_view(), name="community-resource-folder"),
    path("resource-library/", ResourceLibraryView.as_view(), name="community-resource-library"),
    path("posts/<int:post_id>/resource-settings/", ResourceSettingsView.as_view(), name="community-resource-settings"),
    path("posts/<int:post_id>/read/", ResourceReadView.as_view(), name="community-resource-read"),
    path("posts/<int:post_id>/attachments/<int:att_id>/open/", ResourceOpenView.as_view(), name="community-resource-open"),
    path("posts/<int:post_id>/attachments/<int:att_id>/activity/", ResourceActivityView.as_view(), name="community-resource-activity"),
    path("qna-lectures/", QnaStudentLecturesView.as_view(), name="community-qna-lectures"),
    path("admin/qna-assignments/", QnaAssignmentDirectoryView.as_view(), name="community-qna-assignments"),
    path("review-chat/settings/", ReviewChatSettingsView.as_view(), name="review-chat-settings"),
    path("review-chat/rooms/", ReviewChatRoomsView.as_view(), name="review-chat-rooms"),
    path("review-chat/contacts/", ReviewChatContactsView.as_view(), name="review-chat-contacts"),
    path("review-chat/direct/", ReviewChatDirectView.as_view(), name="review-chat-direct"),
    path("review-chat/rooms/<slug:room_id>/messages/", ReviewChatMessagesView.as_view(), name="review-chat-messages"),
    path("review-chat/rooms/<slug:room_id>/read/", ReviewChatReadView.as_view(), name="review-chat-read"),
    path("", include(router.urls)),
    path("admin/", include(admin_router.urls)),
    path("admin/stats/", CommunityStatsView.as_view(), name="community-admin-stats"),
    path("admin/user-blocks/", CommunityUserBlockView.as_view(), name="community-admin-user-block-list"),
    path("admin/user-blocks/<int:user_id>/", CommunityUserBlockView.as_view(), name="community-admin-user-block-detail"),
    # Notifications (학생/학부모/staff 본인 알림)
    path("notifications/", CommunityNotificationListView.as_view(), name="community-notification-list"),
    path("notifications/unread-count/", CommunityNotificationUnreadCountView.as_view(), name="community-notification-unread-count"),
    path("notifications/<int:pk>/read/", CommunityNotificationReadView.as_view(), name="community-notification-read"),
    path("notifications/mark-all-read/", CommunityNotificationMarkAllReadView.as_view(), name="community-notification-mark-all-read"),
    # Landing public — 비로그인 외부 학부모 접근 가능 (hero_carousel post kind용)
    path("landing/public-posts/", LandingPublicPostsView.as_view(), name="community-landing-public-posts"),
    # 비공개 개발자 지원 티켓 (tenant staff ↔ platform operator)
    path("support/", SupportTicketListCreateView.as_view(), name="community-support-list-create"),
    # Platform inbox (OWNER_TENANT owner/superuser — dev_app)
    path("platform/inbox/", PlatformInboxListView.as_view(), name="platform-inbox-list"),
    path("platform/inbox/<int:post_id>/replies/", PlatformInboxReplyView.as_view(), name="platform-inbox-reply"),
    path("platform/inbox/<int:post_id>/attachments/<int:att_id>/download/", PlatformInboxAttachmentDownloadView.as_view(), name="platform-inbox-attachment-download"),
    path("platform/inbox/leads/<int:lead_id>/", PlatformInboxLeadDetailView.as_view(), name="platform-inbox-lead-detail"),
    path("platform/inbox/incidents/<int:incident_id>/", PlatformInboxIncidentDetailView.as_view(), name="platform-inbox-incident-detail"),
]
