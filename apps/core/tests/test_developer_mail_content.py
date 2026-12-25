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
            ["demo", at(demo), "수강 관리", "신청자  신청자\n연락처  010-0000-0000\n시연 신청"],
            ["contact", at(contact), "수강 관리", "신청자  신청자\n연락처  010-0000-0000\n도입 문의"],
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

    def test_html_is_plain_text_with_visible_contacts_but_no_links_or_codes(self):
        PostEntity.objects.create(
            tenant=self.school, support_kind="bug", title="[BUG] 저장\n qa@example.test",
            content=(
                '<p>첫 줄<br>둘째 &amp; 셋째</p><a href="https://example.test/private">문의</a> '
                "010-0000-0000 qa&#64;example.test https://example.test 인증번호:123456"
            ),
        )
        [entry] = mail_details([DeveloperMailEvent.objects.get()])
        self.assertEqual(entry[2:], [
            "저장 qa@example.test", "첫 줄\n둘째 & 셋째\n문의 010-0000-0000 qa@example.test [가림] [가림]",
        ])

    def test_only_submitted_contacts_in_replies_reports_and_support_reminders(self):
        ticket = PostEntity.objects.create(
            tenant=self.school, support_kind="feedback", title="[FB] 전화 02-000-0000",
            content="qa+tag@example.test 인증번호 123456",
        )
        PostReply.objects.create(tenant=self.school, post=ticket, content="연락 010 0000 0000 비밀번호: qa-secret")
        OpsAuditLog.objects.create(
            target_tenant=self.school, action="user_incident.manual",
            payload={"description": "신고 qa@example.test", "route": "private@example.test"},
        )
        events = list(DeveloperMailEvent.objects.order_by("pk"))
        events.append(DeveloperMailEvent(kind="unanswered_inbox", tenant=self.school, alert_context={
            "source": "support", "inbox_id": ticket.pk,
        }))
        details = mail_details(events)
        self.assertEqual(details[0][2:], ["전화 02-000-0000", "qa+tag@example.test [가림]"])
        self.assertEqual(details[1][2:], ["전화 02-000-0000", "연락 010 0000 0000 [가림]"])
        self.assertEqual(details[2][2:], ["문제 신고", "신고 qa@example.test"])
        self.assertEqual(details[3][2:], details[0][2:])

    def test_contact_fields_are_plain_text_and_redacted_even_without_a_message(self):
        lead = self.lead(message="")
        LandingConsultRequest.objects.filter(pk=lead.pk).update(
            name="QA\nOTP: 123456", phone="비밀번호:01000000000", interest="재설정 토큰=qa-secret",
        )
        [entry] = mail_details([DeveloperMailEvent.objects.get()])
        self.assertEqual(entry[2:], ["재설정 [가림]", "신청자  QA [가림]\n연락처  [가림]\n(작성한 본문 없음)"])

    def test_credentials_in_ticket_title_and_followup_preserve_neighboring_contacts(self):
        ticket = PostEntity.objects.create(
            tenant=self.school, support_kind="bug", title="[BUG] 인증번호는 123 456 qa@example.test",
            content="문자로 받은 123456 인증번호\n비밀번호： [a b c] 연락처: 010-0000-0000",
        )
        PostReply.objects.create(
            tenant=self.school, post=ticket,
            content="인증번호 12-34-56<br>비밀번호: qa-secret! 연락처: 010-0000-0000 qa@example.test",
        )
        original, reply = mail_details(list(DeveloperMailEvent.objects.order_by("pk")))
        self.assertEqual(original[2], "[가림] qa@example.test")
        self.assertEqual(reply[2], original[2])
        self.assertEqual(original[3], "문자로 받은 [가림] 인증번호\n[가림] 연락처: 010-0000-0000")
        self.assertEqual(reply[3], "[가림]\n[가림] 연락처: 010-0000-0000 qa@example.test")

    def test_whole_credentials_hidden_and_surrounding_prose_preserved(self):
        for example in (
            "토큰: Bearer SAMPLE", "Authorization: Bearer FAKE", "Authorization: Basic c2FtcGxl",
            "bearer\tSAMPLE", "access_token=sample", "API KEY: 'two words'", "인증번호 123456",
            "인증 코드가 １２３４５６", "OTP: 123456", "비밀번호 1234", "비번은 Abc123!",
            "임시 비밀번호: '테스트 123!'", "비밀번호가 한글Pass!", "비번: qa+tag@example.test",
            "인증번호: 010-0000-0000", "인증번호\n123 456", "인증번호123456", "OTP is 123456",
            "verification_code:123456", 'password="two words"', "reset_token=qa-key", "X-Amz-Signature=abc",
            "비밀번호 : ui#Q(A)123", "인증번호: 1 2 3 4 5 6", "OTP 번호: 123456", "비밀번호: 010 0000 0000",
            "인증번호(6자리): 123456", "[인증번호] 123456", "암호: qa@example.test", "비밀번호\u200b: qa-secret",
            "비밀번호가 [a b c]", "인증번호는 [123 456]", "인증번호 12 34 56", "OTP 123\n456",
            "비밀번호 확인: QA-1234", "인증번호입니다: 123456", "OTP is: 123456", "password_confirmation=qa-key",
            "인증번호(OTP) 123456", "OTP(인증번호)는 123456", "임시 비밀번호입니다. 010abc#",
            "비밀번호는 다음과 같습니다: abc123!", "인증번호는 다음과 같습니다.\n123456",
        ):
            with self.subTest(example=example):
                self.assertEqual(plain(f"로그인오류({example})입니다"), "로그인오류([가림])입니다")
        for message in (
            "비밀번호 변경 오류입니다", "인증번호가 안 와요", "비밀번호는 어떻게 바꾸나요?",
            "qa+tag@example.test", "qa.team@sub.example.test", "010-0000-0000", "+82 10 0000 0000",
            "인증번호가 오지 않아요. 문의:otp-help@example.test", "비밀번호를 잊었어요", "www.qa@example.test",
            "비밀번호가 틀렸다고 나옵니다", "인증번호가 010-0000-0000(으)로 발송되었습니다.",
            "주문번호 123456", "학생 1234명", "20261225", "01000000000", "otp123@example.test",
            "인증번호가 6자리인데 안 옵니다",
            "인증번호를 010-0000-0000으로 보내주세요",
            "인증번호 010-0000-0000으로 안와요", "인증번호가 010-0000-0000으로 안 와요",
            "인증번호: 010-0000-0000으로 받아요",
            "A" * 10_000, "a." * 5_000,
        ):
            self.assertEqual(plain(message), message)
        self.assertEqual(plain("010 0000 0000 인증번호 123456"), "010 0000 0000 [가림]")
        self.assertEqual(plain("인증 문의\n  123456  \n전화 010-0000-0000"), "인증 문의\n[가림]\n전화 010-0000-0000")
        self.assertEqual(plain("１２３４５６"), "[가림]")
        self.assertEqual(plain("Your OTP is: 123456"), "Your [가림]")
        pasted = plain('{"initial_password":"qa-key","password_confirmation":"qa-key","otp":123456,"email":"qa@example.test"}')
        self.assertNotIn("qa-key", pasted)
        self.assertNotIn("123456", pasted)
        self.assertIn("qa@example.test", pasted)
        self.assertEqual(plain("ops:qa-secret@db.example.test:5432 문의:qa@example.test"), "[가림] 문의:qa@example.test")

    def test_code_questions_and_reset_links_do_not_expose_secrets(self):
        for message in (
            "비밀번호가 한글123456 맞나요?", "인증번호는 123456인가요?", "123456이 인증번호 맞나요?",
            "123456 is your verification code", "https://example.test/reset?token=123456",
            "example.test/?signature=123456", "인증<br>번호: <b>123456</b>", "/password/reset/123456",
            "123456은(는) 인증 코드입니다", "재설정 https://example.test/r/123456?email=qa@example.test",
        ):
            with self.subTest(message=message):
                self.assertNotIn("123456", plain(message, html=True))

    def test_password_confirmation_and_input_fields_mask_the_value_after_the_label(self):
        for label in (
            "비밀번호 확인은", "비밀번호 확인란에는", "비밀번호확인용:", "비밀 번호 확인 값 은",
            "비밀번호 확인용 입력란에", "비밀번호 입력란은", "비밀번호 입력 값이", "비번 확인란 =",
            "인증번호 입력 칸에", "인증번호 확인 값:",
        ):
            with self.subTest(label=label):
                self.assertEqual(plain(f"{label} QA-1234 입니다. qa@example.test"), "[가림] 입니다. qa@example.test")
        self.assertEqual(plain("비밀번호 확인이 안 됩니다"), "비밀번호 확인이 안 됩니다")

    def test_korean_text_survives_in_full_and_oversized_batches_are_bounded(self):
        message = "상담문의" * 500
        for _ in range(3):
            self.lead(message=message)
        events = list(DeveloperMailEvent.objects.order_by("pk"))
        with self.assertNumQueries(1):
            details = mail_details(events)
        self.assertEqual([row[3].splitlines()[-1] for row in details], [message, message])
        self.assertLessEqual(len(json.dumps(details, ensure_ascii=False).encode()), CONTENT_BYTES)
        PostEntity.objects.create(
            tenant=self.school, support_kind="feedback", title="긴 제안", content=message * 4,
        )
        [long_entry] = mail_details([DeveloperMailEvent.objects.get(kind="feedback")])
        self.assertTrue(long_entry[3].startswith(message))
        self.assertIn("문의 운영함", long_entry[3])
        self.assertLessEqual(len(json.dumps([long_entry], ensure_ascii=False).encode()), CONTENT_BYTES)
