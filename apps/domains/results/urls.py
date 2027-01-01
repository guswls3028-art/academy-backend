# PATH: apps/domains/results/urls.py
from django.urls import path
from rest_framework.routers import DefaultRouter
from apps.domains.results.views.homework_inspection_view import HomeworkInspectionView, HomeworkInspectionWorkbookView

from apps.domains.results.views.student_exam_result_view import MyExamResultView
from apps.domains.results.views.review_exam_report import MyReviewExamReportView, ReviewExamSettingsView, StaffReviewExamReportView
from apps.domains.results.views.student_exam_attempts_view import MyExamAttemptsView

from apps.domains.results.views.admin_exam_analysis_insights_view import AdminExamAnalysisInsightsView
from apps.domains.results.views.admin_exam_results_view import AdminExamResultsView
from apps.domains.results.views.admin_exam_summary_view import AdminExamSummaryView
from apps.domains.results.views.admin_exam_result_detail_view import AdminExamResultDetailView
from apps.domains.results.views.admin_exam_item_score_view import AdminExamItemScoreView
from apps.domains.results.views.admin_exam_total_score_view import AdminExamTotalScoreView
from apps.domains.results.views.admin_exam_objective_score_view import AdminExamObjectiveScoreView
from apps.domains.results.views.admin_exam_subjective_score_view import AdminExamSubjectiveScoreView
from apps.domains.results.views.admin_representative_attempt_view import AdminRepresentativeAttemptView
from apps.domains.results.views.admin_exam_attempts_view import AdminExamAttemptsView
from apps.domains.results.views.admin_exam_sitting_view import AdminExamSittingView
from apps.domains.results.views.admin_exam_result_excel_import_view import (
    AdminExamAnalysisExcelExportView,
    AdminExamResultExcelImportView,
    AdminExamResultExcelTemplateView,
    AdminExamWrongNoteExcelExportView,
)
from apps.domains.results.views.admin_exam_manual_grading_view import (
    AdminExamManualGradingView,
)
from apps.domains.results.views.admin_exam_manual_answers_view import (
    AdminExamManualAnswersView,
)

from apps.domains.results.views.admin_session_exams_view import AdminSessionExamsView
from apps.domains.results.views.admin_session_exams_summary_view import AdminSessionExamsSummaryView
from apps.domains.results.views.session_score_summary_view import SessionScoreSummaryView
from apps.domains.results.views.session_scores_view import (
    SessionScoreCorrectionView,
    SessionScoresView,
)
from apps.domains.results.views.score_draft_view import ScoreDraftView, ScoreDraftCommitView
from apps.domains.results.views.session_reorder_view import SessionReorderView
from apps.domains.results.views.session_total_config_view import SessionTotalConfigView

from apps.domains.results.views.admin_result_fact_view import AdminResultFactView
from apps.domains.results.views.admin_student_grades_view import AdminStudentGradesView
from apps.domains.results.views.admin_landing_stats_view import AdminResultsLandingStatsView
from apps.domains.results.views.teacher_dashboard_counts_view import TeacherDashboardCountsView
from apps.domains.results.views.admin_enterprise_analytics_view import AdminEnterpriseAnalyticsView
from apps.domains.results.views.admin_student_performance_view import AdminStudentPerformanceView
from apps.domains.results.views.admin_student_reported_score_view import (
    AdminStudentReportedScoreReviewView,
)
from apps.domains.results.views.school_report_views import (
    MyOutstandingSchoolReportsView,
    MySchoolReportView,
    SchoolReportDetailView,
    SchoolReportRequestView,
    SchoolReportRosterView,
)

from apps.domains.results.views.choice_analysis import ExamChoiceAnalysisView
from apps.domains.results.views.scan_publication import AdminScanDecisionView, AdminScanPageView, StudentScanPageView
from apps.domains.results.views.question_types import (
    ExamQuestionTypesView,
    FeedbackContextView,
    QuestionTypeDetailView,
    QuestionTypeImportView,
    QuestionTypePreviewView,
    QuestionTypeReportView,
    QuestionTypesView,
    QuestionTypeTemplateView,
)
from apps.domains.results.views.question_stats_views import (
    AdminExamQuestionStatsView,
    ExamQuestionWrongDistributionView,
    ExamTopWrongQuestionsView,
)

from apps.domains.results.views.wrong_note_view import WrongNoteView
from apps.domains.results.views.wrong_note_reports import MyWrongNoteReportsView, WrongNoteCollectionView
from apps.domains.results.views.wrong_note_templates import (
    WrongNoteForms, WrongNoteFormDetail, WrongNoteFormSample, WrongNotePreview,
)
from apps.domains.results.views.wrong_note_batch_view import (
    WrongNoteRangeView, WrongNoteBatchCreateView, WrongNoteBatchDetailView,
    WrongNoteBatchDownloadView, WrongNoteBatchRetryView,
)
from apps.domains.results.views.wrong_note_pdf_view import WrongNotePDFCreateView
from apps.domains.results.views.wrong_note_pdf_status_view import WrongNotePDFStatusView
from apps.domains.results.views.wrong_note_source_view import (
    WrongNoteSelectedPreviewView,
    WrongNoteSourceCatalogView,
)

from apps.domains.results.views.exam_attempt_view import ExamAttemptViewSet
from apps.domains.results.views.admin_clinic_targets_view import (
    AdminClinicMissingExamWaiveView,
    AdminClinicTargetsView,
)
from apps.domains.results.views.admin_attempt_history_view import AdminAttemptHistoryView
from apps.domains.results.views.session_work_roster_view import SessionWorkRosterView

from apps.support.results.clinic_route_dependencies import AdminClinicBookingViewSet

from apps.domains.results.views.report_photo import AccountPhotoView, PhotoOcrRetryView

urlpatterns = [
    path("school-reports/me/photo/", AccountPhotoView.as_view(), name="school-report-account-photo"),
    path("school-reports/photo-ocr/<int:file_id>/retry/", PhotoOcrRetryView.as_view(), name="school-report-photo-retry"),
    path("school-reports/", SchoolReportRosterView.as_view(), name="school-report-roster"),
    path("school-reports/me/outstanding/", MyOutstandingSchoolReportsView.as_view(), name="school-report-outstanding"),
    path("school-reports/me/", MySchoolReportView.as_view(), name="school-report-me"),
    path("school-reports/requests/", SchoolReportRequestView.as_view(), name="school-report-requests"),
    path("school-reports/<int:student_id>/", SchoolReportDetailView.as_view(), name="school-report-detail"),
    path("admin/sessions/<int:session_id>/total-config/", SessionTotalConfigView.as_view(), name="session-total-config"),
    path("me/exams/<int:exam_id>/", MyExamResultView.as_view(), name="my-exam-result"),
    path("me/exams/<int:exam_id>/attempts/", MyExamAttemptsView.as_view(), name="my-exam-attempts"),
    path("admin/exams/<int:exam_id>/summary/", AdminExamSummaryView.as_view(), name="admin-exam-summary"),
    path("admin/exams/<int:exam_id>/results/", AdminExamResultsView.as_view(), name="admin-exam-results"),
    path("admin/exams/<int:exam_id>/review-report/settings/", ReviewExamSettingsView.as_view()),
    path("admin/exams/<int:exam_id>/review-report/<int:enrollment_id>/", StaffReviewExamReportView.as_view()),
    path("me/exams/<int:exam_id>/review-report/", MyReviewExamReportView.as_view()),
    path(
        "admin/exams/<int:exam_id>/result-import/template/",
        AdminExamResultExcelTemplateView.as_view(),
        name="admin-exam-result-import-template",
    ),
    path(
        "admin/exams/<int:exam_id>/result-import/",
        AdminExamResultExcelImportView.as_view(),
        name="admin-exam-result-import",
    ),
    path(
        "admin/exams/<int:exam_id>/analysis-insights/",
        AdminExamAnalysisInsightsView.as_view(),
        name="admin-exam-analysis-insights",
    ),
    path(
        "admin/exams/<int:exam_id>/analysis-export/",
        AdminExamAnalysisExcelExportView.as_view(),
        name="admin-exam-analysis-export",
    ),
    path(
        "admin/exams/<int:exam_id>/wrong-note-export/",
        AdminExamWrongNoteExcelExportView.as_view(),
        name="admin-exam-wrong-note-export",
    ),
    path(
        "admin/exams/<int:exam_id>/manual-grading/",
        AdminExamManualGradingView.as_view(),
        name="admin-exam-manual-grading",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/manual-answers/",
        AdminExamManualAnswersView.as_view(),
        name="admin-exam-manual-answers",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/",
        AdminExamResultDetailView.as_view(),
        name="admin-exam-result-detail",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/items/<int:question_id>/",
        AdminExamItemScoreView.as_view(),
        name="admin-exam-item-score",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/score/",
        AdminExamTotalScoreView.as_view(),
        name="admin-exam-total-score",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/objective/",
        AdminExamObjectiveScoreView.as_view(),
        name="admin-exam-objective-score",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/subjective/",
        AdminExamSubjectiveScoreView.as_view(),
        name="admin-exam-subjective-score",
    ),
    path(
        "admin/exams/<int:exam_id>/representative-attempt/",
        AdminRepresentativeAttemptView.as_view(),
        name="admin-representative-attempt",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/attempts/",
        AdminExamAttemptsView.as_view(),
        name="admin-exam-attempts",
    ),
    path(
        "admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/attempts/<int:attempt_id>/sitting/",
        AdminExamSittingView.as_view(),
        name="admin-exam-sitting",
    ),
    path("admin/exams/<int:exam_id>/questions/", AdminExamQuestionStatsView.as_view(), name="admin-exam-question-stats"),
    path("me/exams/<int:exam_id>/scan/<int:page>/", StudentScanPageView.as_view()),
    path("admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/scan/", AdminScanDecisionView.as_view()),
    path("admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/scan/<int:page>/", AdminScanPageView.as_view()),
    path("admin/exams/<int:exam_id>/choice-analysis/", ExamChoiceAnalysisView.as_view()),
    path("admin/question-types/", QuestionTypesView.as_view()),
    path("admin/question-types/<int:type_id>/", QuestionTypeDetailView.as_view()),
    path("admin/question-types/template/", QuestionTypeTemplateView.as_view()),
    path("admin/question-types/preview/", QuestionTypePreviewView.as_view()),
    path("admin/question-types/import/", QuestionTypeImportView.as_view()),
    path("admin/exams/<int:exam_id>/question-types/", ExamQuestionTypesView.as_view()),
    path("admin/exams/<int:exam_id>/question-types/report/", QuestionTypeReportView.as_view()),
    path("admin/exams/<int:exam_id>/enrollments/<int:enrollment_id>/feedback-context/", FeedbackContextView.as_view()),
    path(
        "admin/exams/<int:exam_id>/questions/<int:question_id>/wrong-distribution/",
        ExamQuestionWrongDistributionView.as_view(),
        name="admin-exam-question-wrong-distribution",
    ),
    path(
        "admin/exams/<int:exam_id>/questions/top-wrong/",
        ExamTopWrongQuestionsView.as_view(),
        name="admin-exam-top-wrong-questions",
    ),
    path(
        "admin/sessions/<int:session_id>/score-summary/",
        SessionScoreSummaryView.as_view(),
        name="session-score-summary",
    ),
    path("admin/sessions/<int:session_id>/scores/", SessionScoresView.as_view(), name="admin-session-scores"),
    path("admin/sessions/<int:session_id>/work-roster/", SessionWorkRosterView.as_view(), name="admin-session-work"),
    path(
        "admin/sessions/<int:session_id>/score-correction/",
        SessionScoreCorrectionView.as_view(),
        name="admin-session-score-correction",
    ),
    path("admin/sessions/<int:session_id>/reorder/", SessionReorderView.as_view(), name="admin-session-reorder"),
    path("admin/sessions/<int:session_id>/score-draft/", ScoreDraftView.as_view(), name="admin-session-score-draft"),
    path("admin/sessions/<int:session_id>/score-draft/commit/", ScoreDraftCommitView.as_view(), name="admin-session-score-draft-commit"),
    path("admin/sessions/<int:session_id>/exams/", AdminSessionExamsView.as_view(), name="admin-session-exams"),
    path(
        "admin/sessions/<int:session_id>/exams/summary/",
        AdminSessionExamsSummaryView.as_view(),
        name="admin-session-exams-summary",
    ),
    path("admin/facts/", AdminResultFactView.as_view(), name="admin-result-facts"),
    path("admin/student-grades/", AdminStudentGradesView.as_view(), name="admin-student-grades"),
    path(
        "admin/student-performance/",
        AdminStudentPerformanceView.as_view(),
        name="admin-student-performance",
    ),
    path(
        "admin/reported-scores/<int:score_id>/review/",
        AdminStudentReportedScoreReviewView.as_view(),
        name="admin-student-reported-score-review",
    ),
    path("admin/analytics/", AdminEnterpriseAnalyticsView.as_view(), name="admin-enterprise-analytics"),
    path("admin/landing-stats/", AdminResultsLandingStatsView.as_view(), name="admin-results-landing-stats"),
    path("admin/teacher-dashboard-counts/", TeacherDashboardCountsView.as_view(), name="teacher-dashboard-counts"),
    path("admin/attempt-history/", AdminAttemptHistoryView.as_view(), name="admin-attempt-history"),
    path("admin/clinic-targets/", AdminClinicTargetsView.as_view(), name="admin-clinic-targets"),
    path(
        "admin/clinic-targets/waive-missing/",
        AdminClinicMissingExamWaiveView.as_view(),
        name="admin-clinic-targets-waive-missing",
    ),
    path("wrong-notes", WrongNoteView.as_view(), name="wrong-note"),
    path("wrong-notes/forms/", WrongNoteForms.as_view(), name="wrong-note-forms"),
    path("wrong-notes/forms/sample/", WrongNoteFormSample.as_view(), name="wrong-note-form-sample"),
    path("wrong-notes/forms/preview/", WrongNotePreview.as_view(), name="wrong-note-form-preview"),
    path("wrong-notes/forms/<int:pk>/", WrongNoteFormDetail.as_view(), name="wrong-note-form"),
    path("wrong-notes/range/", WrongNoteRangeView.as_view(), name="wrong-note-range"),
    path("wrong-notes/collection/", WrongNoteCollectionView.as_view(), name="wrong-note-collection"),
    path("wrong-notes/my-reports/", MyWrongNoteReportsView.as_view(), name="my-wrong-note-reports"),
    path("wrong-notes/batches/", WrongNoteBatchCreateView.as_view(), name="wrong-note-batch-create"),
    path("wrong-notes/batches/<int:batch_id>/", WrongNoteBatchDetailView.as_view(), name="wrong-note-batch"),
    path("wrong-notes/batches/<int:batch_id>/retry/", WrongNoteBatchRetryView.as_view(), name="wrong-note-batch-retry"),
    path("wrong-notes/batches/<int:batch_id>/download/", WrongNoteBatchDownloadView.as_view(), name="wrong-note-batch-download"),
    path(
        "wrong-notes/sources/",
        WrongNoteSourceCatalogView.as_view(),
        name="wrong-note-source-catalog",
    ),
    path(
        "wrong-notes/preview/",
        WrongNoteSelectedPreviewView.as_view(),
        name="wrong-note-selected-preview",
    ),
    path("wrong-notes/pdf/", WrongNotePDFCreateView.as_view(), name="wrong-note-pdf-create"),
    path("wrong-notes/pdf/<int:job_id>/", WrongNotePDFStatusView.as_view(), name="wrong-note-pdf-status"),
    path("wrong-notes/documents/", WrongNotePDFCreateView.as_view(), name="wrong-note-document-create"),
    path(
        "wrong-notes/documents/<int:job_id>/",
        WrongNotePDFStatusView.as_view(),
        name="wrong-note-document-status",
    ),
]

router = DefaultRouter()
router.register("exam-attempts", ExamAttemptViewSet, basename="exam-attempts")
router.register("admin/clinic-bookings", AdminClinicBookingViewSet, basename="admin-clinic-bookings")
urlpatterns += router.urls

from apps.domains.results.views.parent_assessment_comments_view import (
    AdminParentAssessmentCommentsView, AdminParentAssessmentCommentView, ParentAssessmentCommentsView,
)
from apps.domains.results.views.weekly_guide import (
    WeeklyGuideView, WeeklyGuidePreviewView, WeeklyGuideConfirmView, WeeklyGuideGrantsView, ParentWeeklyGuideView,
)
urlpatterns += [
    path("admin/sessions/<int:session_id>/weekly-guide/", WeeklyGuideView.as_view(), name="weekly-guide"),
    path("me/weekly-guides/<int:session_id>/", ParentWeeklyGuideView.as_view(), name="parent-weekly-guide"),
    path("admin/sessions/<int:session_id>/weekly-guide/preview/", WeeklyGuidePreviewView.as_view(), name="weekly-guide-preview"),
    path("admin/sessions/<int:session_id>/weekly-guide/confirm/", WeeklyGuideConfirmView.as_view(), name="weekly-guide-confirm"),
    path("admin/sessions/<int:session_id>/weekly-guide/grants/", WeeklyGuideGrantsView.as_view(), name="weekly-guide-grants"),
    path("admin/sessions/<int:session_id>/homework/<int:homework_id>/inspection/", HomeworkInspectionView.as_view()),
    path("admin/sessions/<int:session_id>/homework/<int:homework_id>/inspection/workbook/", HomeworkInspectionWorkbookView.as_view()),
    path("admin/sessions/<int:session_id>/<str:kind>/<int:assessment_id>/parent-comments/", AdminParentAssessmentCommentsView.as_view()),
    path("admin/sessions/<int:session_id>/<str:kind>/<int:assessment_id>/parent-comments/<int:enrollment_id>/", AdminParentAssessmentCommentView.as_view()),
    path("parent/assessment-comments/", ParentAssessmentCommentsView.as_view()),
]
