"""Cross-domain fixtures for the mixed OMR results contract tests."""

from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.exams.models import (
    AnswerKey,
    Exam,
    ExamEnrollment,
    ExamQuestion,
    Sheet,
)
from apps.domains.exams.views.exam_recalculate_view import ExamRecalculateView
from apps.domains.lectures.models import Lecture, Session
from apps.domains.progress.dispatcher import dispatch_progress_pipeline
from apps.domains.progress.models import (
    AssessmentCorrection,
    ClinicLink,
    ProgressPolicy,
    SessionProgress,
)
from apps.domains.progress.services.session_calculator import SessionProgressCalculator
from apps.domains.students.models import Student
from apps.domains.submissions.models import (
    OMRRecognitionRun,
    OMRStudentMatch,
    OmrUploadBatch,
    OmrUploadBatchItem,
    Submission,
    SubmissionAnswer,
)
from apps.domains.submissions.views.exam_omr_batch_upload_view import (
    OmrUploadBatchCompletionClaimView,
    OmrUploadBatchDetailView,
    OmrUploadBatchListView,
)
from apps.domains.submissions.views.submission_view import SubmissionViewSet
from apps.domains.submissions.services.ai_omr_result_mapper import apply_omr_ai_result


def make_omr_review_fixture(*, peer_phone):
    from apps.domains.submissions.tests.test_omr_tenant_realuse_flow import OMRMapperReviewPolicyTests

    return OMRMapperReviewPolicyTests(methodName="runTest")._make_exam(peer_phone=peer_phone)


__all__ = [
    "make_omr_review_fixture",
    "AnswerKey",
    "AssessmentCorrection",
    "ClinicLink",
    "Enrollment",
    "Exam",
    "ExamEnrollment",
    "ExamQuestion",
    "ExamRecalculateView",
    "Lecture",
    "OMRRecognitionRun",
    "OMRStudentMatch",
    "OmrUploadBatch",
    "OmrUploadBatchItem",
    "OmrUploadBatchCompletionClaimView",
    "OmrUploadBatchDetailView",
    "OmrUploadBatchListView",
    "ProgressPolicy",
    "Session",
    "SessionEnrollment",
    "SessionProgress",
    "SessionProgressCalculator",
    "Sheet",
    "Student",
    "Submission",
    "SubmissionAnswer",
    "SubmissionViewSet",
    "dispatch_progress_pipeline",
    "apply_omr_ai_result",
]
