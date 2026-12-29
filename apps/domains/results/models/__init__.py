# apps/domains/results/models/__init__.py

from .homework_inspection import HomeworkInspection
from .choice_analysis import ExamChoicePublication
from .scan_publication import ScanPublication
from .question_types import ExamQuestionTypeAssignment, QuestionTypeDefinition
from .result import Result
from .result_item import ResultItem
from .result_fact import ResultFact
from .exam_attempt import ExamAttempt
from .wrong_note_pdf import WrongNoteBatch, WrongNotePDF
from .wrong_note_collection import WrongNoteCollection, WrongNoteReport
from .wrong_note_template import WrongNoteTemplate
from .exam_result import ExamResult
from .score_edit_draft import ScoreEditDraft
from .report_photo import ReportPhotoGrant, SchoolReportPhoto
from .student_reported_score import StudentReportedScore

# ❌ SubmissionAnswer 제거됨 (raw input은 submissions 도메인 책임)

__all__ = [
    "HomeworkInspection",
    "ExamChoicePublication",
    "ScanPublication",
    "ExamQuestionTypeAssignment",
    "QuestionTypeDefinition",
    "Result",
    "ResultItem",
    "ResultFact",
    "ExamAttempt",
    "WrongNotePDF",
    "WrongNoteBatch",
    "WrongNoteCollection",
    "WrongNoteReport",
    "WrongNoteTemplate",
    "ExamResult",
    "ScoreEditDraft",
    "ReportPhotoGrant",
    "SchoolReportPhoto",
    "StudentReportedScore",
]

from .parent_assessment_comment import ParentAssessmentComment, ParentAssessmentCommentRevision
from .weekly_guide import WeeklyGuide, WeeklyGuideDispatch, WeeklyGuideGrant, WeeklyGuideStudent, WeeklyGuidePublication
from .review_exam import ReviewExamReportProfile
