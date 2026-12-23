from django.test import TestCase

from apps.domains.results.tests import test_online_assessment_totals as fixtures
from apps.support.student_app.photo_choices import add_photo_choices
from tests.results import test_exam_online_access as access


class StudentExamPhotoTest(TestCase):
    setUp = fixtures.OnlineAssessmentTotalsTests.setUp
    call = access.ExamOnlineAccessTests.call
    change = access.ExamOnlineAccessTests.change

    def test_optional_centers_only_for_choice_questions_and_with_normal_admission(self):
        self.sheet.choice_count = 4
        self.sheet.essay_count = 1
        self.sheet.save(update_fields=["choice_count", "essay_count"])
        self.exam.grading_mode = "mixed"
        self.exam.choice_question_count = 4
        self.exam.save(update_fields=["grading_mode", "choice_question_count"])
        self.answer_key.answers[str(self.questions[-1].pk)] = "해설참조"
        self.answer_key.save(update_fields=["answers"])
        path = f"/api/v1/student/exams/{self.exam.pk}/questions/"
        ordinary = self.call(path=path, user=self.user)
        self.assertEqual(len(ordinary), 5)
        self.assertFalse(any("photo_choices" in q for q in ordinary))
        layout = self.call(path=path, data={"photo_layout": "1"}, user=self.user)
        for question in layout[:4]:
            cells = question.pop("photo_choices")
            self.assertEqual(len(cells), 5)
            self.assertTrue(all(set(cell) == {"x", "y"} for cell in cells))
        self.assertEqual(ordinary, layout)
        self.change(self.call()["items"], False)
        self.call(path=path, data={"photo_layout": "1"}, user=self.user, expected=403)

    def test_sparse_choice_numbering_and_unsupported_sheet(self):
        rows = [{"question_kind": "choice", "number": i} for i in [1, 3, 7, 8]]
        add_photo_choices(rows)
        self.assertEqual(len({q["photo_choices"][0]["y"] for q in rows}), 4)
        large = [{"question_kind": "choice", "number": n + 1} for n in range(61)]
        add_photo_choices(large)
        self.assertFalse(any("photo_choices" in q for q in large))
