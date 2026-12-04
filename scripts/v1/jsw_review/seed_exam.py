"""Run inside the dedicated JSW API candidate with manage.py shell; uses no external adapters."""
import os

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from apps.api.config.settings import jeongseongwon_review_env as review
from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.core.models.ops_audit import OpsAuditLog
from apps.core.models.user import user_internal_username
from apps.domains.results.models import ExamAttempt, Result, ResultFact, ResultItem, ReviewExamReportProfile


ACTION = "jsw_review.seed_exam_reports.v1"
LECTURE = "검수 예시 · 주간 영어"
TITLES = ("검수 예시 · 영어 실모 1회", "검수 예시 · 영어 실모 2회")
LABELS = ("주제", "어법", "빈칸 추론", "문장 순서", "글의 요지")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def dedicated_profile():
    require(os.environ.get("DJANGO_SETTINGS_MODULE") == "apps.api.config.settings.jeongseongwon_review"
            and settings.JSW_REVIEW_EXAM_REPORT_ENABLED and settings.ALLOWED_HOSTS == [review.HOST],
            "Dedicated review settings required.")
    review.validate_review_environment(os.environ)
    require(connection.vendor == "postgresql", "Dedicated PostgreSQL required.")


def dedicated_database():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(),current_user")
        require(cursor.fetchone() == (review.RESOURCE_ENV["DB_NAME"], review.RESOURCE_ENV["DB_USER"]),
                "Unexpected database target.")
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [ACTION])


def populate():
    tenant = Tenant.objects.select_for_update().get(pk=review.TENANT_ID, code=review.TENANT_CODE, is_active=True)
    require(Tenant.objects.count() == 1 and list(TenantDomain.objects.filter(is_active=True)
            .values_list("tenant_id", "host")) == [(review.TENANT_ID, review.HOST)], "Dedicated tenant and host required.")
    receipt = OpsAuditLog.objects.filter(target_tenant=tenant, action=ACTION, result="success").first()
    if receipt:
        return {"state": "preserved", "exam_ids": receipt.payload["exam_ids"]}
    User = get_user_model()
    users = {}
    for role in ("student", "teacher"):
        users[role] = User.objects.get(tenant=tenant, username=user_internal_username(tenant, "review-" + role),
                                       is_active=True, is_superuser=False)
        require(TenantMembership.objects.filter(tenant=tenant, user=users[role], role=role, is_active=True).exists(),
                "Synthetic demo login membership required.")
    student = apps.get_model("students", "Student").objects.select_for_update().get(
        tenant=tenant, user=users["student"], ps_number="JSWDEMO01", deleted_at__isnull=True)
    lecture = apps.get_model("lectures", "Lecture").objects.get(tenant=tenant, title=LECTURE, is_active=True)
    Enrollment = apps.get_model("enrollment", "Enrollment")
    roster = [Enrollment.objects.get(tenant=tenant, lecture=lecture, student=student)]
    field = {"HIGH": "high_school", "MIDDLE": "middle_school", "ELEMENTARY": "elementary_school"}[student.school_type]
    school = getattr(student, field)
    require(not school or school == "검수 예시학교", "Existing demo school requires review; no student data overwritten.")
    if not school:
        setattr(student, field, "검수 예시학교")
        student.save(update_fields=[field])
    Exam = apps.get_model("exams", "Exam")
    require(not Exam.objects.filter(tenant=tenant, title__in=TITLES).exists(), "Demo exam namespace occupied.")
    for index in range(1, 5):
        code = f"JSWX{index:02d}"
        internal = user_internal_username(tenant, code)
        require(not User.objects.filter(username=internal).exists(), "Demo account namespace occupied.")
        user = User.objects.create_user(username=internal, tenant=tenant, is_active=False, password=None)
        peer = apps.get_model("students", "Student").objects.create(
            user=user, tenant=tenant, name=f"검수 표본 {index}", ps_number=code, omr_code=f"9900000{index}",
            school_type=student.school_type, **{field: "검수 예시학교" if index <= 2 else "검수 두번째학교"})
        roster.append(Enrollment.objects.create(tenant=tenant, student=peer, lecture=lecture))
    Session = apps.get_model("lectures", "Session")
    first = Session.objects.get(lecture=lecture, order=1, section=None)
    second = Session.objects.filter(lecture=lecture, section=None, order=2).first()
    if second is None:
        second = Session.objects.create(lecture=lecture, order=2, title="검수 예시 · 2주차")
    else:
        require(second.title == "검수 예시 · 2주차", "Existing second session requires review.")
    exam_ids = []
    for index, session in enumerate((first, second)):
        exam = Exam.objects.create(tenant=tenant, title=TITLES[index], subject="영어", max_score=100, pass_score=60,
                                   answer_visibility="hidden", student_results_published=True, student_rank_published=True,
                                   student_cohort_size_published=True)
        exam.sessions.add(session)
        exam_ids.append(exam.pk)
        sheet = apps.get_model("exams", "Sheet").objects.create(exam=exam, total_questions=5, choice_count=5)
        questions = [apps.get_model("exams", "ExamQuestion").objects.create(sheet=sheet, number=i + 1, question_kind="choice", score=20)
                     for i in range(5)]
        apps.get_model("exams", "AnswerKey").objects.create(exam=exam, answers={str(q.pk): str(q.number) for q in questions})
        ReviewExamReportProfile.objects.create(exam=exam, question_types={str(q.pk): LABELS[q.number - 1] for q in questions})
        for pupil, enrollment in enumerate(roster):
            apps.get_model("enrollment", "SessionEnrollment").objects.get_or_create(tenant=tenant, session=session, enrollment=enrollment)
            apps.get_model("exams", "ExamEnrollment").objects.create(exam=exam, enrollment=enrollment)
            marks = [(q.number + pupil + index) % (3 + index) != 0 for q in questions]
            if pupil == 0 and index == 0:
                marks[0] = False
            score = 20 * sum(marks)
            sub = apps.get_model("submissions", "Submission").objects.create(
                tenant=tenant, user=enrollment.student.user, enrollment=enrollment, target_type="exam", target_id=exam.id,
                source="online", status="done", meta={"synthetic_review_fixture": True})
            attempt = ExamAttempt.objects.create(exam=exam, enrollment=enrollment, submission_id=sub.pk, attempt_index=1,
                                                status="done", meta={"total_score": score, "max_score": 100})
            result = Result.objects.create(target_type="exam", target_id=exam.pk, enrollment=enrollment, attempt=attempt,
                                           submitted_at=timezone.now(), total_score=score, objective_score=score, max_score=100)
            for q, correct in zip(questions, marks):
                answer = str(q.number if correct else q.number % 5 + 1)
                apps.get_model("submissions", "SubmissionAnswer").objects.create(
                    tenant=tenant, submission=sub, exam_question_id=q.pk, answer=answer)
                values = {"source": "online", "answer": answer, "is_correct": correct, "score": 20 if correct else 0, "max_score": 20}
                ResultItem.objects.create(result=result, question=q, **values)
                ResultFact.objects.create(target_type="exam", target_id=exam.pk, attempt=attempt, submission_id=sub.pk,
                                          enrollment=enrollment, question_id=q.pk, **values)
    for role, url in (("teacher", f"admin/exams/{exam_ids[-1]}/review-report/{roster[0].pk}/"),
                      ("student", f"me/exams/{exam_ids[-1]}/review-report/")):
        client = APIClient(HTTP_HOST=review.HOST, REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_PROTO="https")
        client.force_authenticate(users[role])
        response = client.get("/api/v1/results/" + url, secure=True)
        require(response.status_code == 200, "Synthetic exam report HTTP verification failed.")
        data = response.json()
        require(data.get("status") == "ready" and [r["exam_id"] for r in data["trends"]] == exam_ids
                and data["trends"][-1]["school"]["count"] == 3 and data["trends"][-1]["class"]["count"] == 5
                and len(data["questions"]) == 5, "Synthetic report cohort verification failed.")
    OpsAuditLog.objects.create(target_tenant=tenant, action=ACTION, summary="검수 예시 실모 2회 구성",
                               payload={"exam_ids": exam_ids}, result="success")
    return {"state": "created", "exam_ids": exam_ids}


def seed():
    dedicated_profile()
    with transaction.atomic():
        dedicated_database()
        return populate()


if __name__ in ("__main__", "django.core.management.commands.shell"):
    print(seed())
