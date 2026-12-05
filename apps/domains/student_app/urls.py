# PATH: C:\academy\apps\domains\student_app\urls.py
from django.urls import path
from apps.support.student_app.attendance_qr_dependencies import StudentQrRecordView, StudentQrResolveView

from .dashboard.views import StudentDashboardView
from .sessions.views import (
    StudentSessionListView,
    StudentSessionDetailView,
    StudentAttendanceSummaryView,
    StudentSessionClearPastView,
    StudentSessionHideView,
    StudentSessionUnhideView,
)
from .exams.views import (
    StudentExamListView,
    StudentExamDetailView,
    StudentExamQuestionsView,
    StudentExamSubmitView,
)
from .results.views import (
    MyExamResultView,
    MyExamResultItemsView,
    MyGradesAnalyticsView,
    MyGradesSummaryView,
)
from .profile.views import StudentProfileView
from apps.support.student_app.fee_route_dependencies import (
    review_payment_routes,
    StudentFeeInvoiceListView,
    StudentFeeInvoiceDetailView,
    StudentFeePaymentListView,
)

# ✅ NEW
from .media.views import (
    StudentSessionVideoListView,
    StudentVideoPlaybackView,
    StudentReviewWatchView,
    StudentVideoProgressView,
    StudentVideoForwardSkipView,
    StudentPublicSessionView,
    StudentVideoMeView,
    StudentVideoStatsView,
    StudentVideoLikeView,
    StudentVideoCommentListView,
    StudentVideoCommentDetailView,
)

urlpatterns = [
    path("attendance/qr/resolve/", StudentQrResolveView.as_view()),
    path("attendance/qr/record/", StudentQrRecordView.as_view()),
    # 내 프로필 (학생 전용) — GET/PATCH
    path("me/", StudentProfileView.as_view()),

    # Dashboard
    path("dashboard/", StudentDashboardView.as_view()),

    # Sessions
    path("sessions/me/", StudentSessionListView.as_view()),
    path("sessions/clear-past/", StudentSessionClearPastView.as_view()),
    path("sessions/hide/", StudentSessionHideView.as_view()),
    path("sessions/unhide/", StudentSessionUnhideView.as_view()),
    path("sessions/<int:pk>/", StudentSessionDetailView.as_view()),

    # Attendance summary (학생 본인 출결 누적)
    path("attendance/summary/", StudentAttendanceSummaryView.as_view()),

    # Exams
    path("exams/", StudentExamListView.as_view()),
    path("exams/<int:pk>/", StudentExamDetailView.as_view()),
    path("exams/<int:pk>/questions/", StudentExamQuestionsView.as_view()),
    path("exams/<int:pk>/submit/", StudentExamSubmitView.as_view()),

    # Results
    path("results/me/exams/<int:exam_id>/", MyExamResultView.as_view()),
    path("results/me/exams/<int:exam_id>/items/", MyExamResultItemsView.as_view()),
    path("grades/", MyGradesSummaryView.as_view()),
    path("grades/analytics/", MyGradesAnalyticsView.as_view()),

    # ✅ Video (Student Consumer)
    path("video/me/", StudentVideoMeView.as_view()),
    path("video/me/stats/", StudentVideoStatsView.as_view()),
    path("video/public-session/", StudentPublicSessionView.as_view()),
    path("video/sessions/<int:session_id>/videos/", StudentSessionVideoListView.as_view()),
    path("video/videos/<int:video_id>/playback/", StudentVideoPlaybackView.as_view()),
    path("video/videos/<int:video_id>/review-watch/", StudentReviewWatchView.as_view()),
    path("video/videos/<int:video_id>/progress/", StudentVideoProgressView.as_view()),
    path("video/videos/<int:video_id>/forward-skip/", StudentVideoForwardSkipView.as_view()),
    path("video/videos/<int:video_id>/like/", StudentVideoLikeView.as_view()),
    path("video/videos/<int:video_id>/comments/", StudentVideoCommentListView.as_view()),
    path("video/comments/<int:comment_id>/", StudentVideoCommentDetailView.as_view()),

    # Fees (수납 조회)
    path("fees/invoices/", StudentFeeInvoiceListView.as_view()),
    path("fees/invoices/<int:pk>/", StudentFeeInvoiceDetailView.as_view()),
    *review_payment_routes(),
    path("fees/payments/", StudentFeePaymentListView.as_view()),
]
