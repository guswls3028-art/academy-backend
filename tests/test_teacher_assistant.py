import json
import threading
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.adapters.ai import teacher_draft
from apps.core.management.commands.setup_ymath_realuse_scenario import Command
from apps.core.models import OpsAuditLog, Tenant, TenantMembership
from apps.domains.community.api.views.post_views import PostViewSet
from apps.domains.community.models import CommunityUserBlock, PostEntity, PostMapping
from apps.domains.enrollment.models import Enrollment
from apps.domains.lectures.models import Lecture, Session
from apps.domains.students.models import Student
from apps.domains.teacher_app.assistant.notices import NoticeConfirm, NoticePreview
from apps.domains.teacher_app.models import TeacherOpsExecution
from apps.domains.tools import teacher_draft as tool


class PlannerTests(SimpleTestCase):
    def plan(self, instruction, **output):
        with patch.object(teacher_draft, "_request", return_value=json.dumps(output)):
            return teacher_draft.generate_teacher_draft("assistant", {"today": "2026-12-31", "instruction": instruction})

    def test_recovers_date_from_instruction_only_and_never_trusts_actions(self):
        result = self.plan("내일 클리닉 명단", intent="clinic_roster", date="2032-01-02",
                           sql="do not execute", text="완료", tenant_id=1)
        self.assertEqual(result["date"], "2027-01-01")
        self.assertEqual(set(result), {"task", "intent", "date", "text"})
        self.assertNotIn("완료", result["text"])
        self.assertEqual(self.plan("2027-01-02 클리닉 예약", intent="clinic_roster")["date"], "2027-01-02")
        for text in ("클리닉 예약자", "오늘과 내일 명단", "2월 31일"):
            self.assertNotIn("date", self.plan(text, intent="clinic_roster", date="2027-01-01"))
        self.assertEqual(self.plan("삭제", intent="delete")["intent"], "help")
        self.assertEqual(self.plan("삭제", intent="manage", destination="https://example.org")["intent"], "help")
        editor = self.plan("공지 수정", intent="manage", destination="notices", post_id=9)
        self.assertEqual(editor["destination"], "notices")
        self.assertNotIn("post_id", editor)
        for intent in ("omr", "video", "student", "today"):
            self.assertEqual(set(self.plan("도와줘", intent=intent, title="게시됨", content="내용", id=1)),
                             {"task", "intent", "text"})

    def test_only_plain_reviewable_drafts_and_no_external_input(self):
        result = self.plan("강의 공지 올려줘", intent="notice", session_id=32)
        self.assertNotIn("session_id", result)
        self.assertNotIn("content", result)
        result = self.plan("필기도구 공지", intent="notice", title="준비물", content="필기도구")
        self.assertEqual(result["content"], "필기도구")
        for bad in ("<img>", "010-0000-0000", "https://example.org"):
            with self.assertRaises(ValueError):
                self.plan("공지", intent="notice", content=bad)
        with patch.object(teacher_draft, "_request") as request:
            for value in ("https://example.org/a?token=private", "D:\\folder", "/home/student",
                          "01012345678", "person@example.org", "password: abc", "02-1234-5678",
                          "folder\\student.mp4", "example.org/secret", "010 1234 5678", "강의자료.mp4"):
                with self.assertRaises(ValueError):
                    teacher_draft.generate_teacher_draft("assistant", {"instruction": value, "today": "2026-12-28"})
            request.assert_not_called()

    def test_counter_includes_tenant_but_no_prompt_or_actor(self):
        with patch("apps.core.tenant.context.get_current_tenant", return_value=SimpleNamespace(pk=42)), \
                self.assertLogs(teacher_draft.__name__, level="INFO") as logs:
            teacher_draft._record_usage("gpt-6-luna", 370, 70)
        event = logs.records[0]
        self.assertEqual((event.event, event.tenant_id, event.input_tokens, event.output_tokens),
                         ("teacher_assistant_usage", 42, 370, 70))
        self.assertFalse(hasattr(event, "actor_user_id"))
        self.assertFalse(hasattr(event, "instruction"))


class NoticeFixture:
    def setUp(self):
        super().setUp()
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(name="AI", code="qa-teacher-agent")
        self.teacher = self.member("teacher")
        self.lecture = Lecture.objects.create(tenant=self.tenant, title="정규반", name="정규반", subject="과학")
        self.session = Session.objects.create(lecture=self.lecture, order=1, regular_order=1, title="1차시")
        self.data = {"lecture_id": self.lecture.pk, "session_id": self.session.pk,
                     "title": "안내", "content": "준비물\n<수학> & 공책"}

    def member(self, role, tenant=None):
        tenant = tenant or self.tenant
        user = get_user_model().objects.create_user(username=f"qa_{role}", tenant=tenant)
        TenantMembership.ensure_active(tenant=tenant, user=user, role=role)
        return user

    def call(self, view, data, *, user=None, tenant=None, fmt="json"):
        request = self.factory.post("/", data, format=fmt)
        force_authenticate(request, user=user or self.teacher)
        request.tenant = tenant or self.tenant
        return view.as_view()(request)

    def preview(self, **changes):
        response = self.call(NoticePreview, {**self.data, **changes})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response["Cache-Control"], "no-store")
        return {"token": response.data["token"]}


class TeacherAssistantTests(NoticeFixture, TestCase):
    def test_disposable_scenario_requires_a_matching_receipt_and_removes_protected_fk(self):
        self.tenant.code = "qa-ymath-realuse-fe-1-1-abcdef012345"
        self.tenant.save(update_fields=["code"])
        started = timezone.now()
        self.call(NoticeConfirm, self.preview())
        with self.assertRaises(CommandError):
            Command._delete_reviewed_notice_receipts(self.tenant, None)
        with self.assertRaises(CommandError):
            Command._delete_reviewed_notice_receipts(self.tenant, timezone.now())
        self.assertTrue(TeacherOpsExecution.objects.exists())
        Command._delete_reviewed_notice_receipts(self.tenant, started)
        self.assertFalse(TeacherOpsExecution.objects.exists())
        self.assertFalse(OpsAuditLog.objects.filter(action="teacher.assistant.notice").exists())
        self.assertTrue(PostEntity.objects.exists())
        self.tenant.delete()
        self.assertFalse(PostEntity.objects.exists())

    def test_preview_and_retry_and_actual_student_read(self):
        confirmation = self.preview()
        self.assertFalse(PostEntity.objects.exists())
        self.assertFalse(TeacherOpsExecution.objects.exists())
        first = self.call(NoticeConfirm, confirmation)
        self.assertEqual(first.status_code, 200)
        self.assertFalse(first.data["replayed"])
        again = self.call(NoticeConfirm, confirmation)
        post = PostEntity.objects.get()
        self.assertEqual(again.data, {"post_id": post.pk, "replayed": True})
        self.assertEqual(post.mappings.get().node.session_id, self.session.pk)
        self.assertIn("&lt;수학&gt;", post.content)
        self.assertNotIn("공책", str(OpsAuditLog.objects.get(action="teacher.assistant.notice").payload))
        student_user = self.member("student")
        student = Student.objects.create(tenant=self.tenant, user=student_user, name="학생", ps_number="QA007",
                                         phone="01011112222", parent_phone="01033334444", omr_code="11112222")

        def read():
            request = self.factory.get("/")
            request.tenant = self.tenant
            force_authenticate(request, user=student_user)
            return PostViewSet.as_view({"get": "retrieve"})(request, pk=post.pk)

        self.assertEqual(read().status_code, 404)
        Enrollment.objects.create(tenant=self.tenant, lecture=self.lecture, student=student, status="ACTIVE")
        self.assertEqual(read().data["title"], self.data["title"])
        self.assertEqual(self.call(NoticeConfirm, confirmation, user=student_user).status_code, 403)

    def test_explicit_course_target_and_missing_or_ambiguous_values(self):
        for invalid in ({"session_id": ""}, {"session_id": True}, {"session_id": 1.0}, {"node_ids": []}):
            self.assertEqual(self.call(NoticePreview, {**self.data, **invalid}).status_code, 400)
        self.assertEqual(self.call(NoticePreview, {k: v for k, v in self.data.items() if k != "session_id"}).status_code, 400)
        self.call(NoticeConfirm, self.preview(session_id=None))
        node = PostMapping.objects.get().node
        self.assertEqual(node.lecture_id, self.lecture.pk)
        self.assertIsNone(node.session_id)

    def test_legacy_public_video_container_never_becomes_a_notice_target(self):
        token = self.preview()
        Lecture.objects.filter(pk=self.lecture.pk).update(name="전체 공개 영상")
        self.assertEqual(self.call(NoticePreview, self.data).status_code, 404)
        self.assertEqual(self.call(NoticeConfirm, token).status_code, 404)
        self.assertFalse(PostEntity.objects.exists())

    def test_wrong_target_actor_expiry_and_changed_session_fail_closed(self):
        other = Tenant.objects.create(name="Other", code="qa-other-agent")
        outside = self.member("admin", other)
        token = self.preview()
        self.assertEqual(self.call(NoticeConfirm, token, user=self.member("staff")).status_code, 403)
        self.assertEqual(self.call(NoticeConfirm, token, user=outside, tenant=other).status_code, 403)
        self.assertEqual(self.call(NoticePreview, self.data, user=outside, tenant=other).status_code, 404)
        self.assertEqual(self.call(NoticeConfirm, {"token": token["token"] + "bad"}).status_code, 400)
        with patch("apps.domains.teacher_app.assistant.notices.REVIEW_SECONDS", -1):
            self.assertEqual(self.call(NoticeConfirm, token).status_code, 400)
        Session.objects.filter(pk=self.session.pk).update(title="새 차시")
        self.assertEqual(self.call(NoticeConfirm, token).status_code, 400)
        token = self.preview()
        TenantMembership.objects.filter(user=self.teacher).update(is_active=False)
        self.assertEqual(self.call(NoticeConfirm, token).status_code, 403)
        self.assertFalse(PostEntity.objects.exists())
        self.assertFalse(TeacherOpsExecution.objects.exists())

    def test_mapping_failure_rolls_back_then_same_proposal_can_succeed(self):
        token = self.preview()
        with patch("apps.domains.teacher_app.assistant.notices.CommunityService._replace_mappings_for_post"):
            self.assertEqual(self.call(NoticeConfirm, token).status_code, 400)
        self.assertFalse(PostEntity.objects.exists())
        self.assertFalse(TeacherOpsExecution.objects.exists())
        self.assertEqual(self.call(NoticeConfirm, token).status_code, 200)

    def test_community_block_after_preview_also_stops_confirmation(self):
        token = self.preview()
        block = CommunityUserBlock.objects.create(tenant=self.tenant, user=self.teacher)
        self.assertEqual(self.call(NoticePreview, self.data).status_code, 403)
        self.assertEqual(self.call(NoticeConfirm, token).status_code, 403)
        self.assertFalse(TeacherOpsExecution.objects.exists())
        self.assertFalse(PostEntity.objects.exists())
        block.delete()
        self.assertEqual(self.call(NoticeConfirm, self.preview()).status_code, 200)

    def test_no_upload_or_link_in_remote_planner(self):
        with patch.object(tool, "upload_fileobj_to_r2_storage") as upload:
            for args in ({"instruction": "https://example.org"}, {"privacy_confirmed": "false"},
                         {"image": SimpleUploadedFile("image.jpg", b"private")}):
                payload = {"task": "assistant", "instruction": "공지", "privacy_confirmed": "true", **args}
                self.assertEqual(self.call(tool.TeacherDraftCreate, payload, fmt="multipart").status_code, 400)
            upload.assert_not_called()


@skipUnless(connection.vendor == "postgresql", "Row lock requires PostgreSQL")
class ConcurrentConfirmTests(NoticeFixture, TransactionTestCase):
    def test_same_token_in_two_tabs_posts_once(self):
        token = self.preview()
        barrier = threading.Barrier(2)
        results = []

        def confirm():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results.append(self.call(NoticeConfirm, token).data)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True])
        self.assertEqual({r["post_id"] for r in results}, {PostEntity.objects.get().pk})
        self.assertEqual(TeacherOpsExecution.objects.count(), 1)
