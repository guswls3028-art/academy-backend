import io
from datetime import timedelta
from unittest.mock import patch

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import force_authenticate

from academy.application.use_cases.tools.worker_dispatcher import handle_tools_job
from apps.domains.messaging.security import redact_terminal_delivery_payload
from apps.domains.results.models import SchoolReportPhoto, ReportPhotoGrant, StudentReportedScore
from apps.shared.contracts.ai_job import AIJob
from apps.support.messaging.report_photo_delivery import prepare_delivery, target
from apps.domains.results.tests import test_school_report_collection as collection

TERM = collection.TERM


def picture():
    data = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(data, "PNG")
    return SimpleUploadedFile("qa.png", data.getvalue(), "image/png")


@override_settings(
    SOLAPI_KAKAO_PF_ID="TEST-PF", SOLAPI_API_KEY="qa", SOLAPI_API_SECRET="qa", SOLAPI_SENDER="01000000000",
)
class ReportPhotoTests(TestCase):
    setUp = collection.SchoolReportCollectionTests.setUp
    user = collection.SchoolReportCollectionTests.user
    make_student = collection.SchoolReportCollectionTests.make_student
    call = collection.SchoolReportCollectionTests.call
    confirm_alimtalk = collection.SchoolReportCollectionTests.confirm_alimtalk
    request_scores = collection.SchoolReportCollectionTests.request_scores

    def invite(self, reserve=False):
        self.tenant.domains.update_or_create(is_primary=True, defaults={"host": "school.example.test"})
        template = apps.get_model("messaging", "MessageTemplate").objects.create(
            tenant=self.tenant, name="QA request", solapi_status="APPROVED", solapi_template_id="QA-CARD",
            body="#{시험명} 성적표 제출 안내\n#{사이트링크}",
        )
        trigger = "school_report_request"
        apps.get_model("messaging", "AutoSendConfig").objects.create(tenant=self.tenant, trigger=trigger, template=template, enabled=False)
        with override_settings(OWNER_TENANT_ID=self.tenant.pk), patch(
            "apps.domains.messaging.scheduled.process_due_notifications",
        ):
            result = self.call("manual-notification-preview", self.teacher, method="post", body={
                "trigger": trigger, "send_to": "student",
                "context_source": {
                    "type": "school_report_memo", **TERM, "student_ids": [self.student.pk],
                    "teacher_memo": "로그인 없이 성적표 사진 한 장을 제출해 주세요.", "photo_link": True,
                },
            })
            self.assertEqual(result.status_code, 200, result.data)
            self.assertIn("/report-photo#PERSONAL-LINK", result.data["recipients"][0]["message_body"])
            if reserve:
                from apps.domains.messaging.notification_dispatch import consume_preview_token_and_execute

                when = timezone.now() + timedelta(hours=2)
                for _ in range(2):
                    answer = consume_preview_token_and_execute(
                        result.data["preview_token"], self.tenant, session_type="manual",
                        actor_user_id=self.teacher.pk, report_send_at=when,
                    )
                    self.assertEqual(answer["batch_result"]["pending_count"], 1)
                row = apps.get_model("messaging", "ScheduledNotification").objects.get(tenant=self.tenant, trigger=trigger)
                self.assertEqual(row.send_at, when)
                self.assertEqual(row.status, "pending")
                return row
            accepted = self.confirm_alimtalk(result.data["preview_token"])
            self.assertEqual(accepted.status_code, 200, accepted.data)
        row = apps.get_model("messaging", "ScheduledNotification").objects.get(tenant=self.tenant, trigger=trigger)
        data = row.payload
        row.payload = redact_terminal_delivery_payload(trigger=trigger, payload=data)
        row.status = "sent"
        row.save()
        from academy.adapters.db.django.repositories_messaging import mark_notification_sending

        log = apps.get_model("messaging", "NotificationLog").objects.create(
            tenant=self.tenant, message_mode="alimtalk", success=False, status="processing",
            target_type="student", target_id=str(self.student.pk), recipient_fingerprint=row.recipient_fingerprint,
            origin_type=trigger, origin_id=row.origin_id, business_idempotency_key=row.business_idempotency_key,
        )

        def prepare():
            return prepare_delivery(
                data, self.tenant.pk, row.business_idempotency_key, data["alimtalk_replacements"],
                claim_id=log.pk, start_send=lambda: mark_notification_sending(log.pk),
            )

        values, bind = prepare()
        _, stale_bind = prepare()
        from apps.domains.messaging.solapi_mock import MockSolapiMessageService
        from apps.worker.messaging_worker.sqs_main import send_one_alimtalk

        provider = MockSolapiMessageService()
        with patch("apps.worker.messaging_worker.sqs_main._get_solapi_client", return_value=provider), patch.object(
            provider, "send", wraps=provider.send,
        ) as observed:
            result = send_one_alimtalk(
                None, to=data["to"], sender="01000000000", pf_id="TEST-PF", template_id=data["template_id"],
                replacements=values, text=data["text"], before_provider_call=bind,
            )
            self.assertEqual(result["status"], "ok")
            observed.assert_called_once()
            message = observed.call_args.args[0]
        self.assertFalse(stale_bind())
        self.assertTrue(message.kakao_options.disable_sms)
        url = message.kakao_options.variables["#{사이트링크}"]
        self.assertTrue(url.startswith("https://school.example.test/report-photo#"))
        token = url.split("#")[-1]
        self.assertNotIn(token, message.text)
        self.assertNotIn(token, str(data))
        self.assertNotIn(token, str(row.payload))
        self.assertEqual(self.link(token).status_code, 404)
        log.status, log.success = "sent", True
        log.save(update_fields=["status", "success"])
        return token

    def link(self, token, file=None, tenant=None):
        path = reverse("school-report-photo-link")
        data = {"token": token}
        if file:
            data["file"] = file
        req = self.factory.post(path, data, format="multipart" if file else "json")
        req.tenant = tenant or self.tenant
        return resolve(path).func(req)

    def authenticated(self, user, selected=None):
        path = reverse("school-report-account-photo")
        data = {**TERM, "file": picture()}
        if selected:
            data["selected_student_id"] = selected
        req = self.factory.post(path, data, format="multipart", HTTP_X_STUDENT_ID=str(selected or ""))
        req.tenant = self.tenant
        force_authenticate(req, user=user)
        return resolve(path).func(req)

    def test_link_submission_without_login_and_receipt_while_ocr_is_pending(self):
        self.request_scores(self.student, term={**TERM, "require_evidence": True})
        token = self.invite()
        self.assertEqual(self.link(token, tenant=self.other).status_code, 404)
        self.assertEqual(self.link("x" * 43).status_code, 404)
        state = self.link(token)
        self.assertEqual(state.data, {"status": "ready", "exam_label": "2026학년도 1학기 중간고사"})
        self.assertEqual(self.link(token, SimpleUploadedFile("bad.jpg", b"junk", "image/jpeg")).status_code, 400)
        with patch("apps.domains.inventory.views.upload_fileobj_to_r2_storage") as storage, patch(
            "apps.domains.ai.queueing.publisher.publish_ai_job_sqs", return_value=True,
        ) as queue, self.captureOnCommitCallbacks(execute=True):
            response = self.link(token, picture())
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["status"], "submitted")
            self.assertEqual(self.link(token, picture()).data, response.data)
        storage.assert_called_once()
        queue.assert_called_once()
        self.assertFalse(StudentReportedScore.objects.filter(tenant=self.tenant).exists())
        roster = self.call("school-report-roster", self.teacher, query={**TERM, "require_evidence": True})
        self.assertEqual(roster.data["submitted_count"], 1)
        self.assertEqual(roster.data["score_only_count"], 0)
        self.assertEqual(roster.data["evidence_count"], 1)
        self.assertEqual(self.call("school-report-outstanding", self.student.user).data["results"], [])
        self.assertIsNone(target(apps.get_model("messaging", "ScheduledNotification").objects.get(tenant=self.tenant)))
        job = queue.call_args.args[0]
        contract = AIJob(id=job.job_id, type=job.job_type, tenant_id=job.tenant_id, source_domain=job.source_domain,
                         source_id=job.source_id, payload=job.payload)
        with patch("apps.domains.results.services.report_photo_worker.read_original", return_value="수학 88") as read:
            handle_tools_job(contract)
            handle_tools_job(contract)
            read.assert_called_once()
        detail = self.call("school-report-detail", self.teacher, kwargs={"student_id": self.student.pk}, query=TERM)
        self.assertEqual(detail.data["evidence_files"][0]["photo_ocr_text"], "수학 88")
        self.assertEqual(detail.data["status"], "submitted")
        self.assertEqual(detail.data["scores"], [])
        own = self.call("school-report-me", self.student.user, query=TERM)
        self.assertNotIn("photo_ocr_text", own.data["evidence_files"][0])
        self.assertEqual(own.data["status"], "submitted")

    def test_reservation_once_then_exclude_student_who_submitted(self):
        from apps.domains.messaging.scheduled import process_due_notifications

        row = self.invite(reserve=True)
        with patch("apps.domains.messaging.services.enqueue_alimtalk") as queue, patch(
            "apps.domains.inventory.views.upload_fileobj_to_r2_storage",
        ):
            process_due_notifications(notification_ids=[row.pk])
            row.refresh_from_db()
            self.assertEqual(row.status, "pending")
            self.assertEqual(self.authenticated(self.student.user).status_code, 200)
            row.send_at = timezone.now() - timedelta(minutes=1)
            row.save(update_fields=["send_at"])
            process_due_notifications(notification_ids=[row.pk])
            row.refresh_from_db()
            self.assertEqual(row.status, "cancelled")
            queue.assert_not_called()

    def test_expired_staff_access_blocks_delivery(self):
        row = self.invite(reserve=True)
        self.assertIsNotNone(target(row))
        apps.get_model("core", "TenantMembership").objects.filter(
            tenant=self.tenant, user=self.teacher,
        ).update(is_active=False)
        self.assertIsNone(target(row))

    def test_reject_expired_and_reassigned_contact(self):
        token = self.invite()
        self.student.phone = "01000009090"
        self.student.save(update_fields=["phone"])
        self.assertEqual(self.link(token).status_code, 404)
        self.student.phone = "01000001234"
        self.student.save(update_fields=["phone"])
        ReportPhotoGrant.objects.filter(tenant=self.tenant).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.link(token).status_code, 404)

    def test_parent_explicit_child_storage_failure_and_ocr_recovery(self):
        user = self.user(self.tenant, "family", "parent")
        self.student.parent = apps.get_model("parents", "Parent").objects.create(tenant=self.tenant, user=user, name="QA", phone="01000000001")
        self.student.save(update_fields=["parent"])
        with patch("apps.domains.inventory.views.upload_fileobj_to_r2_storage") as storage, patch(
            "apps.domains.inventory.views.compensate_unattached_storage_object",
        ) as cleanup, patch("apps.domains.ai.queueing.publisher.publish_ai_job_sqs", return_value=False):
            self.assertEqual(self.authenticated(user).status_code, 403)
            self.assertEqual(self.authenticated(user, self.second.pk).status_code, 403)
            self.assertEqual(self.authenticated(self.teacher, self.student.pk).status_code, 403)
            storage.assert_not_called()
            storage.side_effect = OSError()
            self.assertEqual(self.authenticated(user, self.student.pk).status_code, 502)
            cleanup.assert_called_once()
            storage.side_effect = None
            with self.captureOnCommitCallbacks(execute=True):
                response = self.authenticated(user, self.student.pk)
                self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.authenticated(self.student.user).data["status"], "submitted")
            photo = SchoolReportPhoto.objects.get(tenant=self.tenant)
            self.assertEqual((photo.origin, photo.ocr_status), ("parent", "failed"))
            params = {"file_id": photo.evidence_file_id}
            self.assertEqual(self.call("school-report-photo-retry", user, method="post", kwargs=params).status_code, 403)
            retry = self.call("school-report-photo-retry", self.teacher, method="post", kwargs=params)
            self.assertEqual(retry.data, {"status": "pending"})
            self.assertEqual(self.call("school-report-photo-retry", self.outside_teacher, tenant=self.other,
                                       method="post", kwargs=params).status_code, 404)
