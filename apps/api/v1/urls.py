# PATH: apps/api/v1/urls.py
# ⚠️ 기존 코드 유지 + support.video 전환 + internal video-worker include

from django.urls import path, include
from apps.domains.student_app.media.views import LegacyStudentSessionVideoListView
from apps.domains.teacher_app.push.student_views import (
    StudentPushKeyView, StudentPushStatusView, StudentPushSubscribeView, StudentPushUnsubscribeView,
)
from apps.domains.video.views.internal_views import (
    VideoProcessingCompleteView,
    VideoBacklogCountView,
    VideoBacklogScoreView,
    VideoAsgInterruptStatusView,
    VideoDlqMarkDeadView,
    VideoDeleteR2InternalView,
    VideoScanStuckView,
    VideoReconcileView,
)

urlpatterns = [
    # =========================
    # Lectures / Attendance
    # =========================
    path("lectures/", include("apps.domains.lectures.urls")),
    path("lectures/", include("apps.domains.attendance.urls")),

    # =========================
    # Core Domains
    # =========================
    path("students/", include("apps.domains.students.urls")),
    path("surveys/", include("apps.domains.surveys.urls")),
    path("enrollments/", include("apps.domains.enrollment.urls")),
    path("fees/", include("apps.domains.fees.urls")),
    path("submissions/", include("apps.domains.submissions.urls")),
    path("exams/", include("apps.domains.exams.urls")),
    path("progress/", include("apps.domains.progress.urls")),

    # =========================
    # Staff / Teacher
    # =========================
    path("staffs/", include("apps.domains.staffs.urls")),
    path("teachers/", include("apps.domains.teachers.urls")),

    # =========================
    # Results / Homework
    # =========================
    path("results/", include("apps.domains.results.urls")),
    path("homework/", include("apps.domains.homework.urls")),
    path("homeworks/", include("apps.domains.homework_results.urls")),

    # =========================
    # Clinic Domain
    # =========================
    path("clinic/", include("apps.domains.clinic.urls")),

    # =========================
    # ✅ Assets Domain
    # =========================
    path("assets/", include("apps.domains.assets.urls")),

    # =========================
    # Storage (인벤토리)
    # =========================
    path("storage/", include("apps.domains.inventory.urls")),

    # =========================
    # Matchup (매치업 — AI 유사 문제)
    # =========================
    path("matchup/", include("apps.domains.matchup.urls")),

    # =========================
    # Community (SSOT)
    # =========================
    path("community/", include("apps.domains.community.api.urls")),

    # =========================
    # Landing Public Community (외부 공개 — 자유게시판/수강후기)
    # =========================
    path("landing-public/", include("apps.domains.landing_public.api.urls")),

    # =========================
    # Messaging (알림톡 잔액/충전/연동/로그)
    # =========================
    path("messaging/", include("apps.domains.messaging.urls")),

    # =========================
    # Core
    # =========================
    path("auth/", include("apps.core.auth_urls")),
    path("core/", include("apps.core.urls")),

    # =========================
    # Billing / Subscription
    # =========================
    path("billing/", include("apps.billing.urls")),

    # =========================
    # ✅ Video Domain (media → video 전환)
    # - URL prefix는 기존 "media/" 유지 (외부 클라이언트 안정성)
    # - include 경로만 video로 전환
    # =========================
    path("media/videos/student/", LegacyStudentSessionVideoListView.as_view(), name="videos-student-list"),
    path("media/", include("apps.domains.video.urls")),

    # =========================
    # AI job 상태 조회 (엑셀 내보내기 등)
    # =========================
    path("jobs/", include("apps.domains.ai.urls")),

    # =========================
    # ✅ Video Worker (internal)
    # /api/v1/internal/video-worker/*
    # =========================
    path("internal/", include("apps.domains.video.urls_internal")),

    # =========================
    # B1: Video BacklogCount (queue_depth_lambda → CloudWatch)
    # =========================
    path(
        "internal/video/backlog-count/",
        VideoBacklogCountView.as_view(),
        name="video-backlog-count",
    ),
    path(
        "internal/video/backlog/",
        VideoBacklogCountView.as_view(),
        name="video-backlog",
    ),
    path(
        "internal/video/backlog-score/",
        VideoBacklogScoreView.as_view(),
        name="video-backlog-score",
    ),
    path(
        "internal/video/asg-interrupt-status/",
        VideoAsgInterruptStatusView.as_view(),
        name="video-asg-interrupt-status",
    ),
    path(
        "internal/video/dlq-mark-dead/",
        VideoDlqMarkDeadView.as_view(),
        name="video-dlq-mark-dead",
    ),
    path(
        "internal/video/scan-stuck/",
        VideoScanStuckView.as_view(),
        name="video-scan-stuck",
    ),
    path(
        "internal/video/reconcile/",
        VideoReconcileView.as_view(),
        name="video-reconcile",
    ),
    path(
        "internal/video/delete-r2/",
        VideoDeleteR2InternalView.as_view(),
        name="video-delete-r2",
    ),

    # =========================
    # Internal (Legacy ACK - kept)
    # =========================
    path(
        "internal/videos/<int:video_id>/processing-complete/",
        VideoProcessingCompleteView.as_view(),
        name="video-processing-complete",
    ),

    # =========================
    # Tools (선생님 편의 도구)
    # =========================
    path("tools/", include("apps.domains.tools.urls")),

    # =========================
    # Student App
    # =========================
    path("student/push/vapid-key/", StudentPushKeyView.as_view()),
    path("student/push/status/", StudentPushStatusView.as_view()),
    path("student/push/subscribe/", StudentPushSubscribeView.as_view()),
    path("student/push/unsubscribe/", StudentPushUnsubscribeView.as_view()),
    path("student/", include("apps.domains.student_app.urls")),

    # =========================
    # Teacher App (모바일 PWA BFF + Push)
    # =========================
    path("teacher-app/", include("apps.domains.teacher_app.urls")),
]
