# apps/domains/exams/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from apps.domains.exams.views.exam_view import ExamViewSet
from apps.domains.exams.views.sheet_view import SheetViewSet
from apps.domains.exams.views.question_view import QuestionViewSet
from apps.domains.exams.views.answer_key_view import AnswerKeyViewSet

from apps.domains.exams.views.exam_asset_view import ExamAssetView
from apps.domains.exams.views.omr_generate_view import GenerateOMRSheetAssetView
from apps.support.omr.route_dependencies import (
    ExamOMRDefaultsView,
    ExamOMREssayScoreMarksView,
    ExamOMRPreviewView,
    ExamOMRPdfView,
)

from apps.domains.exams.views.template_builder_view import TemplateBuilderView
from apps.domains.exams.views.template_editor_view import TemplateEditorView
from apps.domains.exams.views.template_status_view import TemplateStatusView
from apps.domains.exams.views.template_validation_view import TemplateValidationView

from apps.domains.exams.views.regular_from_template_view import RegularExamFromTemplateView
from apps.domains.exams.views.save_as_template_view import SaveAsTemplateView
from apps.domains.exams.views.exam_recalculate_view import ExamRecalculateView
from apps.domains.exams.views.exam_structure_view import ExamStructureEnsureView
from apps.domains.exams.views.template_with_usage_list_view import TemplateWithUsageListView
from apps.domains.exams.views.exam_questions_by_exam_view import ExamQuestionsByExamView
from apps.domains.exams.views.exam_question_init_view import ExamQuestionInitView
from apps.domains.exams.views.question_auto_view import SheetAutoQuestionsView
from apps.domains.exams.views.exam_enrollment_view import ExamEnrollmentManageView
from apps.domains.exams.views.online_access import ExamOnlineAccessView
from apps.domains.exams.views.exam_lecture_assignment_view import ExamLectureAssignmentView
from apps.domains.exams.views.student_exam_view import StudentAvailableExamListView
from apps.domains.exams.views.bulk_template_create_view import BulkTemplateCreateView
from apps.domains.exams.views.pdf_question_extract_view import PdfQuestionExtractView
from apps.domains.exams.views.question_images import QuestionImagesView
from apps.domains.exams.views.segmentation_review_view import (
    ExamSegmentationApproveView,
    ExamSegmentationReviewView,
)
from apps.domains.exams.views.question_explanation_view import (
    ExamExplanationListView,
    ExamExplanationBulkView,
    QuestionExplanationDetailView,
)
from apps.domains.exams.views.exam_image_upload_view import ExamImageUploadView
from apps.domains.exams.views.template_bundle_view import TemplateBundleViewSet, ApplyBundleView

bundle_router = DefaultRouter()
bundle_router.register(r"", TemplateBundleViewSet, basename="template-bundles")

router = DefaultRouter()
# 서브 리소스(answer-keys, sheets, questions)를 빈 prefix("")보다 먼저 등록해야 함.
# 그렇지 않으면 GET/POST /exams/answer-keys/ 가 ExamViewSet detail(pk="answer-keys")로 매칭되어 POST 405 발생.
router.register(r"answer-keys", AnswerKeyViewSet, basename="answer-keys")
router.register(r"sheets", SheetViewSet, basename="exam-sheets")
router.register(r"questions", QuestionViewSet, basename="exam-questions")
router.register(r"", ExamViewSet, basename="exams")

urlpatterns = [
    # =========================
    # Bulk template (원테이크) — /exams/bulk-template/ 먼저 매칭
    # =========================
    path("bulk-template/", BulkTemplateCreateView.as_view()),
    # 템플릿 목록(+사용중인 강의) — router보다 먼저 매칭
    path("templates/with-usage/", TemplateWithUsageListView.as_view()),

    # =========================
    # PDF 문항 분할 (AI) — router 빈 prefix("") detail 패턴이 "pdf-extract"를 pk로 먹으므로 반드시 router 앞에 배치
    # =========================
    path("pdf-extract/", PdfQuestionExtractView.as_view()),
    path(
        "<int:exam_id>/segmentation-review/",
        ExamSegmentationReviewView.as_view(),
        name="exam-segmentation-review",
    ),
    path(
        "<int:exam_id>/segmentation-review/approve/",
        ExamSegmentationApproveView.as_view(),
        name="exam-segmentation-approve",
    ),

    # =========================
    # Template Bundles (묶음)
    # - 빈 prefix ExamViewSet router가 "bundles"를 pk처럼 먼저 먹지 않도록 router 앞에 둔다.
    # =========================
    path("bundles/<int:bundle_id>/apply/", ApplyBundleView.as_view()),
    path("bundles/", include(bundle_router.urls)),

    # =========================
    # Core
    # =========================
    path("", include(router.urls)),

    # =========================
    # Template lifecycle
    # =========================
    path("<int:exam_id>/builder/", TemplateBuilderView.as_view()),
    path("<int:exam_id>/template-editor/", TemplateEditorView.as_view()),
    path("<int:exam_id>/template-status/", TemplateStatusView.as_view()),
    path("<int:exam_id>/template-validation/", TemplateValidationView.as_view()),

    # =========================
    # Regular exam creation
    # =========================
    path("<int:exam_id>/spawn-regular/", RegularExamFromTemplateView.as_view()),
    path("<int:exam_id>/save-as-template/", SaveAsTemplateView.as_view()),
    path("<int:exam_id>/recalculate/", ExamRecalculateView.as_view()),
    path("<int:exam_id>/structure/ensure/", ExamStructureEnsureView.as_view()),

    # =========================
    # Assets / OMR
    # =========================
    path("<int:exam_id>/assets/", ExamAssetView.as_view()),
    path("<int:exam_id>/generate-omr/", GenerateOMRSheetAssetView.as_view()),  # legacy
    path("<int:exam_id>/omr/defaults/", ExamOMRDefaultsView.as_view()),
    path("<int:exam_id>/omr/preview/", ExamOMRPreviewView.as_view()),
    path("<int:exam_id>/omr/pdf/", ExamOMRPdfView.as_view()),
    path("<int:exam_id>/omr/essay-score-marks/", ExamOMREssayScoreMarksView.as_view()),

    # =========================
    # Questions
    # =========================
    path("<int:exam_id>/questions/", ExamQuestionsByExamView.as_view()),
    path("<int:exam_id>/questions/init/", ExamQuestionInitView.as_view()),
    path("sheets/<int:sheet_id>/auto-questions/", SheetAutoQuestionsView.as_view()),

    # =========================
    # Explanations (해설)
    # =========================
    path("<int:exam_id>/explanations/", ExamExplanationListView.as_view()),
    path("<int:exam_id>/explanations/bulk/", ExamExplanationBulkView.as_view()),
    path("questions/<int:question_id>/explanation/", QuestionExplanationDetailView.as_view()),

    # =========================
    # Image upload (문항/해설 이미지)
    # =========================
    path("<int:exam_id>/question-images/", QuestionImagesView.as_view()),
    path("<int:exam_id>/upload-image/", ExamImageUploadView.as_view()),

    # =========================
    # Enrollment
    # =========================
    path("<int:exam_id>/enrollments/", ExamEnrollmentManageView.as_view()),
    path("<int:exam_id>/online-access/", ExamOnlineAccessView.as_view()),
    path(
        "<int:exam_id>/lecture-assignments/",
        ExamLectureAssignmentView.as_view(),
        name="exam-lecture-assignments",
    ),

    # =========================
    # Student
    # =========================
    path("me/available/", StudentAvailableExamListView.as_view()),

]
