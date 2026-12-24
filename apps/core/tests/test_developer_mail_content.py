import json

from django.test import TestCase
from django.utils import timezone

from apps.core.models import DeveloperMailEvent, LandingConsultRequest, OpsAuditLog, Tenant
from apps.core.services.developer_mail_content import CONTENT_BYTES, mail_details, plain
from apps.domains.community.models import PostEntity, PostReply
from apps.domains.community.models.post import LANDING_DESIGN_TITLE_PREFIX


class DeveloperMailContentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = Tenant.objects.create(name="Platform", code="qa-mail-owner")
        cls.school = Tenant.objects.create(name="School", code="qa-mail-school")

    def setUp(self):
        owner = self.settings(OWNER_TENANT_ID=self.owner.pk)
        owner.enable()
        self.addCleanup(owner.disable)

    def lead(self, source="promo-contact", *, tenant=None, consent=True, message="도입 문의"):
        return LandingConsultRequest.objects.create(
            tenant=tenant or self.owner, source=source, privacy_agreed=consent,
            name="신청자", phone="010-0000-0000", admin_memo="내부 기록",
            interest="수강 관리", message=message,
        )

    def test_signal_events_keep_delivery_order_and_only_read_each_source_once(self):
        contact = self.lead()
        demo = self.lead("promo-demo", message="시연 신청")
        bug = PostEntity.objects.create(
            tenant=self.school, support_kind="bug", title="[BUG] 저장", content="저장 오류",
        )
        feedback = PostEntity.objects.create(
            tenant=self.school, support_kind="feedback", title="[FB] 검색", content="기능 제안",
        )
        design = PostEntity.objects.create(
            tenant=self.school, support_kind="feedback",
            title=f"{LANDING_DESIGN_TITLE_PREFIX} 배경", content="색상 변경",
        )
        reply = PostReply.objects.create(tenant=self.school, post=bug, content="추가 설명")
        incident = OpsAuditLog.objects.create(
            target_tenant=self.school, action="user_incident.manual",
            payload={"description": "영상 오류", "context": "비공개 진단 정보"},
        )

        def at(row):
            return timezone.localtime(row.created_at).strftime("%Y-%m-%d %H:%M")

        events = list(DeveloperMailEvent.objects.order_by("-pk"))
        with self.assertNumQueries(4):
            details = mail_details(events)
        self.assertEqual(details, [
            ["incident", at(incident), "문제 신고", "영상 오류"],
            ["followup", at(reply), "저장", "추가 설명"],
            ["design", at(design), "[홈페이지 디자인 요청] 배경", "색상 변경"],
            ["feedback", at(feedback), "검색", "기능 제안"],
            ["bug", at(bug), "저장", "저장 오류"],
            ["demo", at(demo), "수강 관리", "시연 신청"],
            ["contact", at(contact), "수강 관리", "도입 문의"],
        ])
        for event in events:
            event.tenant = self.owner if event.tenant_id == self.school.pk else self.school
        self.assertEqual(mail_details(events), [])

    def test_leads_require_owner_consent_and_exact_promo_source(self):
        valid = self.lead()
        denied = self.lead(consent=False)
        landing = self.lead("landing")
        foreign = self.lead(tenant=self.school)
        self.assertEqual(mail_details([
            DeveloperMailEvent(kind=kind, key=str(lead.pk), tenant=lead.tenant)
            for kind, lead in (
                ("contact", denied), ("contact", landing), ("contact", foreign), ("demo", valid),
            )
        ]), [])
        with self.settings(OWNER_TENANT_ID=None):
            self.assertEqual(mail_details(list(DeveloperMailEvent.objects.all())), [])

    def test_forged_events_cannot_read_student_posts_replies_or_other_audit_actions(self):
        student = PostEntity.objects.create(
            tenant=self.school, title="[BUG] 일반글", author_role="student", content="학생 본문",
        )
        ticket = PostEntity.objects.create(tenant=self.school, title="[BUG] 지원", content="지원 본문")
        replies = [
            PostReply.objects.create(tenant=self.school, post=student, content="일반글 답변"),
            PostReply.objects.create(tenant=self.school, post=ticket, author_role="student", content="학생 댓글"),
            PostReply.objects.create(tenant=self.owner, post=ticket, content="다른 학원 댓글"),
        ]
        audit = OpsAuditLog.objects.create(
            target_tenant=self.school, action="tenant.update", payload={"description": "감사 기록"},
        )
        self.assertEqual(DeveloperMailEvent.objects.get().key, str(ticket.pk))
        self.assertEqual(mail_details([
            DeveloperMailEvent(kind="bug", key=str(student.pk), tenant=self.school),
            DeveloperMailEvent(kind="incident", key=str(audit.pk), tenant=self.school),
            *[DeveloperMailEvent(kind="followup", key=str(r.pk), tenant=r.tenant) for r in replies],
        ]), [])

    def test_html_is_plain_text_and_contacts_are_masked_in_title_and_body(self):
        PostEntity.objects.create(
            tenant=self.school, support_kind="bug", title="[BUG] 저장\n qa@example.test",
            content=(
                '<p>첫 줄<br>둘째 &amp; 셋째</p><a href="https://example.test/private">문의</a> '
                "010-0000-0000 qa&#64;example.test https://example.test 인증번호:123456"
            ),
        )
        [entry] = mail_details([DeveloperMailEvent.objects.get()])
        self.assertEqual(entry[2:], [
            "저장 [가림]", "첫 줄\n둘째 & 셋째\n문의 [가림] [가림] [가림] [가림]",
        ])

    def test_whole_credentials_hidden_and_surrounding_prose_preserved(self):
        for example in (
            "토큰: Bearer SAMPLE", "Authorization: Bearer FAKE", "Authorization: Basic c2FtcGxl",
            "bearer\tSAMPLE", "access_token=sample", "API KEY: 'two words'", "인증번호 123456",
            "인증 코드가 １２３４５６", "OTP: 123456", "비밀번호 1234", "비번은 Abc123!",
            "qa+tag@example.test",
        ):
            with self.subTest(example=example):
                self.assertEqual(plain(f"로그인오류({example})입니다"), "로그인오류([가림])입니다")
        for message in ("비밀번호 변경 오류입니다", "A" * 10_000, "a." * 5_000):
            self.assertEqual(plain(message), message)

    def test_korean_text_survives_in_full_and_oversized_batches_are_bounded(self):
        message = "상담문의" * 500
        for _ in range(3):
            self.lead(message=message)
        events = list(DeveloperMailEvent.objects.order_by("pk"))
        with self.assertNumQueries(1):
            details = mail_details(events)
        self.assertEqual([row[3] for row in details], [message, message])
        self.assertLessEqual(len(json.dumps(details, ensure_ascii=False).encode()), CONTENT_BYTES)
        PostEntity.objects.create(
            tenant=self.school, support_kind="feedback", title="긴 제안", content=message * 4,
        )
        [long_entry] = mail_details([DeveloperMailEvent.objects.get(kind="feedback")])
        self.assertTrue(long_entry[3].startswith(message))
        self.assertIn("문의 운영함", long_entry[3])
        self.assertLessEqual(len(json.dumps([long_entry], ensure_ascii=False).encode()), CONTENT_BYTES)
