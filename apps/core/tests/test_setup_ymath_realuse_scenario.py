import json
import os
import threading
import time
from datetime import date, time as datetime_time, timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from botocore.exceptions import ClientError
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.api.common.auth_jwt import TenantAwareTokenObtainPairSerializer
from apps.core.management.commands.setup_ymath_realuse_scenario import (
    Command,
    ensure_development_notification_fixture,
    ensure_development_messaging_baseline,
)
from apps.core.models import OpsAuditLog, Program, Tenant, TenantMembership
from apps.core.models.user import user_display_username
from apps.domains.parents.models import Parent
from apps.domains.messaging.models import AutoSendConfig, MessageTemplate, NotificationLog, ScheduledNotification
from apps.domains.staffs.models import (
    ExpenseRecord, PayrollSnapshot, Staff, StaffWorkType, WorkMonthLock,
    WorkRecord, WorkType,
)
from apps.domains.video.models import (
    AccessMode,
    Video,
    VideoAccess,
    VideoPlaybackEvent,
    VideoPlaybackSession,
    VideoProgress,
)


class QaR2CleanupRetryTests(SimpleTestCase):
    def setUp(self):
        self.client = self.enterContext(patch.object(Command, "_r2_storage_client")).return_value
        self.sleep = self.enterContext(patch("time.sleep"))
        self.prefixes = Command._qa_r2_prefixes(712)
        self.first = self.prefixes[0] + "first"
        self.second = self.prefixes[0] + "second"

    def list_pages(self, *pages):
        self.client.list_objects_v2.side_effect = [
            {"Contents": [{"Key": key} for key in keys]} for keys in pages
        ] + [{} for _ in self.prefixes]

    @staticmethod
    def client_error(status, operation="DeleteObjects"):
        return ClientError({"Error": {"Code": "test"}, "ResponseMetadata": {"HTTPStatusCode": status}}, operation)

    def check_recovery(self, remaining):
        self.list_pages([self.first, self.second], remaining)
        self.client.delete_objects.side_effect = [self.client_error(500), {}]
        result = Command._cleanup_qa_r2_objects(tenant_id=712)
        self.assertEqual(result, {"deleted": len(remaining), "remaining": 0})
        self.sleep.assert_called_once_with(2)
        sent = [entry.kwargs["Delete"]["Objects"] for entry in self.client.delete_objects.call_args_list]
        expected = [[{"Key": self.first}, {"Key": self.second}]]
        if remaining:
            expected.append([{"Key": key} for key in remaining])
        self.assertEqual(sent, expected)
        prefixes = [entry.kwargs["Prefix"] for entry in self.client.list_objects_v2.call_args_list]
        self.assertEqual(prefixes, [self.prefixes[0]] * (2 if remaining else 1) + list(self.prefixes))

    def test_retries_only_keys_still_listed(self):
        self.check_recovery([self.second])

    def test_lost_acknowledgment_with_empty_prefix_needs_no_second_delete(self):
        self.check_recovery([])

    def test_entire_failed_batch_can_be_retried_once(self):
        self.check_recovery([self.first, self.second])

    def test_repeat_500_on_the_same_batch_fails(self):
        self.list_pages([self.first], [self.first])
        self.client.delete_objects.side_effect = self.client_error(500)
        with self.assertRaises(ClientError):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.assertEqual(self.client.delete_objects.call_count, 2)
        self.sleep.assert_called_once_with(2)

    def test_relist_rejects_an_out_of_scope_key_before_retry(self):
        self.list_pages([self.first], ["tenants/999/foreign"])
        self.client.delete_objects.side_effect = self.client_error(500)
        with self.assertRaisesMessage(CommandError, "outside the exact QA prefix"):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.client.delete_objects.assert_called_once()

    def test_next_prefix_does_not_receive_a_second_retry(self):
        self.list_pages([self.first], [self.first], [], [self.prefixes[1] + "third"])
        self.client.delete_objects.side_effect = [self.client_error(500), {}, self.client_error(500)]
        with self.assertRaises(ClientError):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.assertEqual(self.client.delete_objects.call_count, 3)
        self.sleep.assert_called_once()

    def test_declines_other_delete_statuses_and_disabled_retry(self):
        for status, retry in [(403, True), (503, True), (500, False)]:
            with self.subTest(status=status, retry=retry):
                self.list_pages([self.first])
                self.client.delete_objects.side_effect = self.client_error(status)
                with self.assertRaises(ClientError):
                    Command._cleanup_qa_r2_objects(tenant_id=712, retry_delete_500=retry)
                self.sleep.assert_not_called()

    def test_list_errors_and_per_key_rejections_fail_closed(self):
        self.client.list_objects_v2.side_effect = self.client_error(500, "ListObjectsV2")
        with self.assertRaises(ClientError):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.client.delete_objects.assert_not_called()
        self.list_pages([self.first])
        self.client.delete_objects.return_value = {"Errors": [{"Key": self.first, "Code": "AccessDenied"}]}
        with self.assertRaisesMessage(CommandError, "failed for 1 object"):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.sleep.assert_not_called()

    def test_acknowledged_deletion_still_listed_stops_before_resubmission(self):
        self.list_pages([self.first], [self.first])
        self.client.delete_objects.return_value = {}
        with self.assertRaises(CommandError):
            Command._cleanup_qa_r2_objects(tenant_id=712)
        self.client.delete_objects.assert_called_once()
        self.sleep.assert_not_called()


class QAVideoMultipartCleanupTests(SimpleTestCase):
    key = "tenants/712/video/raw/4/00000000-0000-4000-8000-000000000001.mp4"

    @override_settings(R2_VIDEO_BUCKET="test-video")
    def test_cleans_multipart_pages_and_object_with_zero_readback(self):
        client = Mock()
        uploads = Mock()
        objects = Mock()
        uploads.paginate.side_effect = [
            [{"Uploads": [{"Key": self.key, "UploadId": upload_id}]} for upload_id in ("first", "last")],
            [{}],
        ]
        objects.paginate.side_effect = [[{"Contents": [{"Key": self.key}]}], [{}]]
        client.get_paginator.side_effect = {"list_multipart_uploads": uploads, "list_objects_v2": objects}.get
        with patch.object(Command, "_r2_storage_client", return_value=client):
            result = Command._cleanup_qa_video_raw_upload(tenant_id=712, session_id=4, key=self.key)
        self.assertEqual(result, {"aborted": 2, "deleted": 1, "remaining": 0})
        probe = call(Bucket="test-video", Prefix=self.key)
        self.assertEqual(uploads.paginate.call_args_list, [probe, probe])
        self.assertEqual(objects.paginate.call_args_list, [probe, probe])
        self.assertEqual(client.abort_multipart_upload.call_args_list, [
            call(Bucket="test-video", Key=self.key, UploadId="first"),
            call(Bucket="test-video", Key=self.key, UploadId="last"),
        ])
        client.delete_object.assert_called_once_with(Bucket="test-video", Key=self.key)

    def test_refuses_wrong_scope_and_unexpected_provider_key(self):
        client = Mock()
        client.get_paginator.return_value.paginate.return_value = [
            {"Uploads": [{"Key": self.key + ".other", "UploadId": "unexpected"}]},
        ]
        with patch.object(Command, "_r2_storage_client", return_value=client) as client_factory:
            with self.assertRaisesRegex(CommandError, "exact scoped raw MP4"):
                Command._cleanup_qa_video_raw_upload(tenant_id=713, session_id=4, key=self.key)
            client_factory.assert_not_called()
            with self.assertRaisesRegex(CommandError, "outside the exact QA video key"):
                Command._cleanup_qa_video_raw_upload(tenant_id=712, session_id=4, key=self.key)
        client.abort_multipart_upload.assert_not_called()
        client.delete_object.assert_not_called()

    def test_refuses_remaining_upload_after_abort(self):
        client = Mock()
        client.get_paginator.return_value.paginate.return_value = [
            {"Uploads": [{"Key": self.key, "UploadId": "remaining"}]},
        ]
        with patch.object(Command, "_r2_storage_client", return_value=client):
            with self.assertRaisesRegex(CommandError, "verify zero storage residue"):
                Command._cleanup_qa_video_raw_upload(tenant_id=712, session_id=4, key=self.key)

    @override_settings(R2_VIDEO_BUCKET="test-video")
    def test_raw_preflight_and_exact_completed_length_use_video_bucket(self):
        client = Mock()
        client.get_paginator.return_value.paginate.return_value = [{}]
        client.head_object.return_value = {"ContentLength": 105906176}
        job = Mock()
        job.objects.filter.return_value.exclude.return_value.exists.return_value = False
        video = SimpleNamespace(tenant_id=712, session_id=4, file_key=self.key, status=Video.Status.FAILED)
        models = {("video", "Video"): Video, ("video", "VideoTranscodeJob"): job}
        with patch.object(Command, "_r2_storage_client", return_value=client), patch.object(
            apps, "get_model", side_effect=lambda *args: models[args],
        ):
            self.assertEqual(Command._qa_video_raw_state(tenant_id=712, session_id=4), {"objects": 0, "uploads": 0})
            result = Command._qa_video_multipart_readback(video, objects=1)
        self.assertEqual(client.get_paginator.call_args_list, [call("list_objects_v2"), call("list_multipart_uploads")])
        prefix = call(Bucket="test-video", Prefix="tenants/712/video/raw/4/")
        self.assertEqual(client.get_paginator.return_value.paginate.call_args_list, [prefix, prefix])
        client.head_object.assert_called_once_with(Bucket="test-video", Key=self.key)
        self.assertEqual(result, {"status": Video.Status.FAILED, "content_length": 105906176, "batch_submitted": False})


class SetupYmathRealuseScenarioTests(TestCase):
    def _call_command(self, **kwargs):
        out = StringIO()
        student_count = kwargs.pop("student_count", 2)
        session_count = kwargs.pop("session_count", 3)
        with patch.dict(
            os.environ,
            {"YMATH_REALUSE_SCENARIO_PASSWORD": "scenario-test-password"},
        ):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=out,
                student_count=student_count,
                session_count=session_count,
                **kwargs,
            )
        return out.getvalue()

    def test_frontend_scenario_has_one_unsettled_bill_until_destroyed(self):
        from apps.billing.models import Invoice

        code = "qa-ymath-realuse-fe-123-1-abcdef123456"
        self._call_command(tenant_code=code)
        self._call_command(tenant_code=code)
        invoice = Invoice.objects.get(tenant__code=code)
        self.assertEqual(invoice.status, "PENDING")
        self.assertTrue(invoice.tenant.program.is_subscription_active)
        self._call_command(tenant_code=code, destroy=True)
        self.assertFalse(Invoice.objects.filter(pk=invoice.pk).exists())

    def test_creates_idempotent_ymath_shaped_scenario(self):
        first = self._call_command()
        second = self._call_command()

        self.assertIn("YMATH_REALUSE_SCENARIO_READY", first)
        self.assertIn("YMATH_REALUSE_SCENARIO_READY", second)
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        program = Program.objects.get(tenant=tenant)
        self.assertEqual(program.brand_key, "ymath")
        self.assertFalse(program.feature_flags["section_mode"])
        self.assertEqual(program.feature_flags["clinic_mode"], "remediation")
        self.assertEqual(program.feature_flags["score_output_mode"], "anonymous_billboard")
        self.assertEqual(program.feature_flags["score_summary_column_default"], "exam_wrong")
        self.assertEqual(program.subscription_status, Program.SubscriptionStatus.ACTIVE)
        self.assertEqual(program.subscription_started_at, timezone.localdate())
        self.assertEqual(
            program.subscription_expires_at,
            timezone.localdate() + timedelta(days=365),
        )
        self.assertFalse(program.cancel_at_period_end)
        self.assertTrue(program.is_subscription_active)
        self.assertIn(
            f'"subscription_expires_at": "{program.subscription_expires_at.isoformat()}"',
            second,
        )
        self.assertEqual(tenant.students.count(), 2)
        self.assertEqual(tenant.lectures.count(), 2)
        self.assertEqual(sum(lecture.sessions.count() for lecture in tenant.lectures.all()), 6)
        self.assertEqual(tenant.enrollments.count(), 4)
        self.assertEqual(
            TenantMembership.objects.filter(tenant=tenant, role="admin", is_active=True).count(),
            1,
        )
        self.assertEqual(
            TenantMembership.objects.filter(tenant=tenant, role="student", is_active=True).count(),
            2,
        )
        User = get_user_model()
        teacher = User.objects.get(username=f"t{tenant.id}_ymath-qa-teacher")
        self.assertTrue(teacher.check_password("scenario-test-password"))
        organization_owner = User.objects.get(username=f"t{tenant.id}_ymath-qa-organization-owner")
        self.assertTrue(organization_owner.check_password("scenario-test-password"))
        self.assertFalse(organization_owner.is_superuser)
        self.assertEqual(
            TenantMembership.objects.get(tenant=tenant, user=organization_owner).role,
            "owner",
        )
        self.assertEqual(TenantMembership.objects.get(tenant=tenant, user=teacher).role, "admin")
        student = User.objects.get(username=f"t{tenant.id}_ymath-qa-student-01")
        self.assertTrue(student.check_password("scenario-test-password"))
        self.assertFalse(Video.objects.filter(tenant=tenant).exists())

    def test_development_messaging_baseline_is_idempotent_and_preserves_approved_config(self):
        owner = Tenant.objects.create(
            code="academy-development-owner",
            name="Academy Development Owner",
            is_active=True,
        )
        approved = MessageTemplate.objects.create(
            tenant=owner,
            category=MessageTemplate.Category.SIGNUP,
            name="Existing approved student registration",
            body="#{학생이름}",
            solapi_template_id="existing-approved-registration",
            solapi_status="APPROVED",
            is_system=True,
        )
        existing_config = AutoSendConfig.objects.create(
            tenant=owner,
            trigger="registration_approved_student",
            template=approved,
            enabled=False,
            message_mode="sms",
        )

        with (
            override_settings(
                OWNER_TENANT_ID=owner.id,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
        ):
            ensure_development_messaging_baseline()
            ensure_development_messaging_baseline()

        existing_config.refresh_from_db()
        self.assertEqual(existing_config.template_id, approved.id)
        self.assertTrue(existing_config.enabled)
        self.assertEqual(existing_config.message_mode, "alimtalk")
        configs = AutoSendConfig.objects.filter(
            tenant=owner,
            trigger__in={
                "registration_approved_student",
                "registration_approved_parent",
                "password_reset_student",
                "password_reset_parent",
                "password_find_otp",
            },
        ).select_related("template")
        self.assertEqual(configs.count(), 5)
        otp = configs.get(trigger="password_find_otp").template
        self.assertEqual(otp.solapi_template_id, "development-mock-password_find_otp")
        self.assertEqual(otp.body, "인증번호 #{인증번호}")
        for config in configs:
            self.assertTrue(config.enabled)
            self.assertEqual(config.message_mode, "alimtalk")
            self.assertEqual(config.template.solapi_status, "APPROVED")
            self.assertTrue(config.template.solapi_template_id)
        self.assertEqual(
            MessageTemplate.objects.filter(
                tenant=owner,
                solapi_template_id__startswith="development-mock-",
            ).count(),
            4,
        )

    def test_development_messaging_baseline_bootstraps_missing_exact_owner(self):
        self.assertFalse(Tenant.objects.exists())
        with (
            override_settings(
                OWNER_TENANT_ID=1,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
        ):
            ensure_development_messaging_baseline()

        owner = Tenant.objects.get(pk=1)
        self.assertEqual(owner.code, "academy-development-owner")
        self.assertEqual(owner.name, "Academy Development Owner")
        self.assertTrue(owner.is_active)
        self.assertEqual(AutoSendConfig.objects.filter(tenant=owner).count(), 5)

    def test_development_clinic_cancellation_fixture_is_idempotent_and_tenant_scoped(self):
        tenant = Tenant.objects.create(
            code="qa-ymath-realuse-clinic-fixture",
            name="Clinic Fixture",
            is_active=True,
        )

        with (
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
        ):
            ensure_development_notification_fixture(tenant, "clinic_cancelled")
            ensure_development_notification_fixture(tenant, "clinic_cancelled")
            ensure_development_notification_fixture(tenant, "assignment_not_submitted")
            ensure_development_notification_fixture(tenant, "clinic_reservation_created")
            ensure_development_notification_fixture(tenant, "clinic_reservation_created")

        manual = AutoSendConfig.objects.select_related("template").get(tenant=tenant, trigger="assignment_not_submitted")
        self.assertFalse(manual.enabled)
        self.assertEqual(manual.template.category, MessageTemplate.Category.ASSIGNMENT)

        booking = AutoSendConfig.objects.select_related("template").get(tenant=tenant, trigger="clinic_reservation_created")
        self.assertTrue(booking.enabled)
        self.assertEqual(booking.message_mode, "alimtalk")
        self.assertEqual(booking.template.tenant_id, tenant.id)
        self.assertEqual(booking.template.category, MessageTemplate.Category.CLINIC)
        self.assertEqual(booking.template.body, "#{예약상태} · #{날짜} #{시간}")

        config = AutoSendConfig.objects.select_related("template").get(
            tenant=tenant,
            trigger="clinic_cancelled",
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.message_mode, "alimtalk")
        self.assertEqual(config.template.tenant_id, tenant.id)
        self.assertEqual(config.template.category, MessageTemplate.Category.CLINIC)
        self.assertEqual(
            MessageTemplate.objects.filter(
                tenant=tenant,
                name=config.template.name,
            ).count(),
            1,
        )

    def test_development_messaging_baseline_rejects_owner_identity_drift(self):
        owner = Tenant.objects.create(pk=1, code="unexpected-owner", name="Unexpected Owner")
        with (
            override_settings(
                OWNER_TENANT_ID=1,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
            self.assertRaisesMessage(CommandError, "identity is not exact"),
        ):
            ensure_development_messaging_baseline()

        owner.refresh_from_db()
        self.assertEqual(owner.code, "unexpected-owner")
        self.assertFalse(AutoSendConfig.objects.filter(tenant=owner).exists())

    def test_development_messaging_baseline_rejects_missing_owner_in_nonempty_database(self):
        other = Tenant.objects.create(pk=2, code="existing-development-tenant", name="Existing")
        with (
            override_settings(
                OWNER_TENANT_ID=1,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
            self.assertRaisesMessage(CommandError, "non-empty development database"),
        ):
            ensure_development_messaging_baseline()

        self.assertFalse(Tenant.objects.filter(pk=1).exists())
        self.assertTrue(Tenant.objects.filter(pk=other.pk, code=other.code).exists())
        self.assertFalse(AutoSendConfig.objects.exists())

    def test_development_messaging_baseline_rejects_owner_code_at_other_id(self):
        other = Tenant.objects.create(
            pk=2,
            code="academy-development-owner",
            name="Academy Development Owner",
        )
        with (
            override_settings(
                OWNER_TENANT_ID=1,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
            self.assertRaisesMessage(CommandError, "unexpected tenant ID"),
        ):
            ensure_development_messaging_baseline()

        self.assertFalse(Tenant.objects.filter(pk=1).exists())
        self.assertTrue(Tenant.objects.filter(pk=other.pk, code=other.code).exists())
        self.assertFalse(AutoSendConfig.objects.exists())

    def test_explicit_long_video_fixture_creates_two_proctored_accesses_only(self):
        payload = json.loads(self._call_command(synthetic_long_video=True).splitlines()[-1])

        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        video = Video.objects.get(tenant=tenant)
        accesses = VideoAccess.objects.filter(video=video).order_by("enrollment_id")

        self.assertEqual(video.status, Video.Status.READY)
        self.assertEqual(video.duration, 900)
        self.assertEqual(video.hls_path, "qa-fixtures/video-long/master.m3u8")
        self.assertEqual(video.session, tenant.lectures.order_by("id").first().sessions.order_by("order").first())
        self.assertEqual(accesses.count(), 2)
        self.assertEqual(set(accesses.values_list("access_mode", flat=True)), {AccessMode.PROCTORED_CLASS})
        self.assertEqual(set(accesses.values_list("rule", flat=True)), {"once"})
        self.assertTrue(all(accesses.values_list("is_override", flat=True)))
        self.assertEqual(
            payload["synthetic_long_video"],
            {
                "access_mode": AccessMode.PROCTORED_CLASS,
                "duration_seconds": 900,
                "hls_path": "qa-fixtures/video-long/master.m3u8",
                "video_accesses": 2,
                "video_id": video.id,
            },
        )
        self.assertEqual(
            payload["video_state"],
            {
                "active_playback_sessions": 0,
                "playback_events": 0,
                "playback_sessions": 0,
                "player_errors": 0,
                "proctored_video_accesses": 2,
                "video_accesses": 2,
                "video_progresses": 0,
                "videos": 1,
                "violated_events": 0,
            },
        )

    def test_destroy_removes_only_owned_landing_snapshots(self):
        self._call_command()
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        LandingPage = apps.get_model("core", "LandingPage")
        other = Tenant.objects.create(code="unrelated-landing", name="Unrelated landing")
        owned = LandingPage.objects.create(
            tenant=tenant, draft_config={"brand_name": "Draft"},
            published_config={"brand_name": "Public"}, is_published=True,
        )
        preserved = LandingPage.objects.create(tenant=other, draft_config={"brand_name": "Other"})
        self._call_command(tenant_code=tenant.code, destroy=True)
        self.assertFalse(LandingPage.objects.filter(pk=owned.pk).exists())
        self.assertEqual(LandingPage.objects.get(pk=preserved.pk).draft_config, {"brand_name": "Other"})

    def test_destroy_scopes_feedback_outbox_by_seal_kind_and_post(self):
        self._call_command()
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        code = tenant.code
        other = Tenant.objects.create(code="other-design", name="Other")
        Post = apps.get_model("community", "PostEntity")
        Outbox = apps.get_model("core", "PlatformPushOutbox")
        fields = dict(post_type="board", support_kind="feedback", author_role="staff",
                      title="[FB] [홈페이지 디자인 요청]", content="QA")
        post = Post.objects.create(tenant=tenant, **fields)
        foreign = Post.objects.create(tenant=other, **fields)
        unrelated = Outbox.objects.create(kind="contact", item_id=post.pk)
        owned = Outbox.objects.filter(kind="feedback", item_id=post.pk)
        self.assertEqual(owned.count(), 1)
        created = owned.get().created_at
        for change in ({"status": "processing"}, {"created_at": post.created_at - timedelta(days=1)}):
            owned.update(**change)
            with self.assertRaisesRegex(CommandError, "Feedback notification"):
                self._call_command(tenant_code=code, destroy=True)
            self.assertTrue(Post.objects.filter(pk=post.pk).exists())
            self.assertTrue(owned.exists())
            owned.update(status="pending", created_at=created)
        result = json.loads(self._call_command(tenant_code=code, destroy=True).splitlines()[-1])
        self.assertEqual(result["deleted"]["feedback_notifications"], 1)
        self.assertFalse(owned.exists())
        self.assertFalse(Post.objects.filter(pk=post.pk).exists())
        self.assertTrue(Outbox.objects.filter(pk=unrelated.pk).exists())
        self.assertTrue(Outbox.objects.filter(kind="feedback", item_id=foreign.pk).exists())

    def test_resource_board_has_two_owned_publishers_and_exact_storage_cleanup_prefix(self):
        self._call_command()
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        ResourceAccess = apps.get_model("landing_public", "PublicResourceBoardAccess")
        access = ResourceAccess.objects.get(tenant=tenant)
        self.assertNotEqual(access.publisher_one_id, access.publisher_two_id)
        self.assertEqual(access.publisher_one.tenant_id, tenant.id)
        self.assertEqual(access.publisher_two.tenant_id, tenant.id)
        self.assertEqual(TenantMembership.objects.get(tenant=tenant, user=access.publisher_two).role, "teacher")
        self.assertIn(f"landing-public/resources/{tenant.id}/", Command._qa_r2_prefixes(tenant.id))

    def test_long_video_fixture_requires_exactly_two_students_before_mutation(self):
        with self.assertRaisesMessage(
            CommandError,
            "--synthetic-long-video requires --student-count=2",
        ):
            self._call_command(synthetic_long_video=True, student_count=1)

        self.assertFalse(Tenant.objects.filter(code="qa-ymath-realuse-20260805").exists())

    def test_destroy_reports_zero_video_residue_after_playback_rows(self):
        self._call_command(synthetic_long_video=True)
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        video = Video.objects.get(tenant=tenant)
        access = VideoAccess.objects.filter(video=video).select_related("enrollment").first()
        progress = VideoProgress.objects.create(
            video=video,
            enrollment=access.enrollment,
            progress=0.25,
            last_position=225,
        )
        playback = VideoPlaybackSession.objects.create(
            video=video,
            enrollment=access.enrollment,
            session_id="qa-long-video-session",
            device_id="qa-long-video-device",
            status=VideoPlaybackSession.Status.ACTIVE,
        )
        VideoPlaybackEvent.objects.create(
            video=video,
            enrollment=access.enrollment,
            session_id=playback.session_id,
            user_id=access.enrollment.student.user_id,
            event_type=VideoPlaybackEvent.EventType.PLAYER_ERROR,
            violated=True,
        )
        self.assertIsNotNone(progress.pk)

        out = StringIO()
        call_command(
            "setup_ymath_realuse_scenario",
            tenant_code=tenant.code,
            destroy=True,
            stdout=out,
        )
        payload = json.loads(out.getvalue().splitlines()[-1])

        self.assertEqual(payload["status"], "YMATH_REALUSE_SCENARIO_DESTROYED")
        self.assertEqual(
            payload["video_residue"],
            {
                "active_playback_sessions": 0,
                "playback_events": 0,
                "playback_sessions": 0,
                "player_errors": 0,
                "proctored_video_accesses": 0,
                "video_accesses": 0,
                "video_progresses": 0,
                "videos": 0,
                "violated_events": 0,
            },
        )

    def test_long_video_runtime_scope_preserves_global_cleanup_with_retained_learning_video(self):
        setup = json.loads(self._call_command(synthetic_long_video=True).splitlines()[-1])
        tenant = Tenant.objects.get(pk=setup["tenant_id"])
        video = Video.objects.get(pk=setup["synthetic_long_video"]["video_id"])
        accesses = list(VideoAccess.objects.filter(video=video).select_related("enrollment__student"))
        for ordinal, access in enumerate(accesses):
            VideoProgress.objects.create(video=video, enrollment=access.enrollment, progress=0.8, last_position=720)
            for attempt in range(2):
                session_id = f"qa-scope-{ordinal}-{attempt}"
                VideoPlaybackSession.objects.create(
                    video=video, enrollment=access.enrollment, session_id=session_id,
                    device_id=f"qa-scope-device-{ordinal}", status=VideoPlaybackSession.Status.ENDED,
                )
                VideoPlaybackEvent.objects.create(
                    video=video, enrollment=access.enrollment, session_id=session_id,
                    user_id=access.enrollment.student.user_id,
                    event_type=VideoPlaybackEvent.EventType.FULLSCREEN_ENTER,
                )
        learning = Video.objects.create(
            tenant=tenant, session=video.session, order=2, title="QA learning fixture",
            source_type=Video.SourceType.YOUTUBE, youtube_video_id="VnqgmOJaMGc",
        )
        enrollment = accesses[0].enrollment
        VideoAccess.objects.create(video=learning, enrollment=enrollment)
        VideoProgress.objects.create(video=learning, enrollment=enrollment, progress=0.1, last_position=10)
        VideoPlaybackSession.objects.create(
            video=learning, enrollment=enrollment, session_id="qa-learning-session",
            device_id="qa-learning-device", status=VideoPlaybackSession.Status.ACTIVE,
        )
        VideoPlaybackEvent.objects.create(
            video=learning, enrollment=enrollment, session_id="qa-learning-session",
            user_id=enrollment.student.user_id, event_type=VideoPlaybackEvent.EventType.PLAYER_ERROR,
            violated=True,
        )
        learning.delete()
        self.assertFalse(Video.objects.filter(pk=learning.pk).exists())
        self.assertTrue(Video.all_with_deleted.filter(pk=learning.pk).exists())
        aggregate = Command._video_residue_for_code(tenant.code)
        self.assertEqual(aggregate["videos"], 2)
        self.assertEqual(aggregate["video_progresses"], 3)
        self.assertEqual(aggregate["playback_sessions"], 5)
        self.assertEqual(aggregate["active_playback_sessions"], 1)
        self.assertEqual(aggregate["player_errors"], 1)
        self.assertEqual(aggregate["violated_events"], 1)
        self.assertEqual(
            Command._synthetic_long_video_state(tenant.code, tenant.id, video.id),
            {
                "videos": 1, "video_accesses": 2, "proctored_video_accesses": 2,
                "video_progresses": 2, "playback_sessions": 4, "active_playback_sessions": 0,
                "playback_events": 4, "player_errors": 0, "violated_events": 0,
            },
        )
        out = StringIO()
        call_command("setup_ymath_realuse_scenario", tenant_code=tenant.code, destroy=True, stdout=out)
        cleanup = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(cleanup["remaining"], {"tenants": 0, "users": 0})
        self.assertEqual(cleanup["video_residue"], dict.fromkeys(aggregate, 0))
        self.assertFalse(Video.all_with_deleted.filter(pk__in=[video.pk, learning.pk]).exists())

    def test_long_video_runtime_scope_rejects_wrong_identity_without_mutation(self):
        setup = json.loads(self._call_command(synthetic_long_video=True).splitlines()[-1])
        tenant = Tenant.objects.get(pk=setup["tenant_id"])
        video = Video.objects.get(pk=setup["synthetic_long_video"]["video_id"])
        other = json.loads(self._call_command(
            synthetic_long_video=True, tenant_code="qa-ymath-realuse-scope-other",
        ).splitlines()[-1])
        for target in (
            (tenant.code, 0, video.id), (tenant.code, True, video.id),
            (tenant.code, tenant.id, 0), (tenant.code, tenant.id, True),
            (tenant.code, tenant.id, "1"), (tenant.code, tenant.id, 2**63),
            (tenant.code, other["tenant_id"], video.id),
            (tenant.code, tenant.id, other["synthetic_long_video"]["video_id"]),
            ("qa-ymath-realuse-absent", tenant.id, video.id),
        ):
            with self.subTest(target=target), self.assertRaises(CommandError):
                Command._synthetic_long_video_state(*target)
        for changed in (
            {"deleted_at": timezone.now()}, {"hls_path": "foreign/master.m3u8"},
            {"duration": 899}, {"source_type": Video.SourceType.YOUTUBE},
            {"status": Video.Status.PENDING}, {"file_key": "unexpected-upload"},
        ):
            original = {key: getattr(video, key) for key in changed}
            Video.all_with_deleted.filter(pk=video.pk).update(**changed)
            with self.subTest(field=next(iter(changed))), self.assertRaises(CommandError):
                Command._synthetic_long_video_state(tenant.code, tenant.id, video.id)
            Video.all_with_deleted.filter(pk=video.pk).update(**original)
        self.assertEqual(Command._synthetic_long_video_state(tenant.code, tenant.id, video.id), setup["video_state"])
        self.assertEqual(Command._video_residue_for_code(tenant.code), setup["video_state"])

    def test_rejects_non_scenario_tenant_code(self):
        with self.assertRaisesMessage(CommandError, "tenant-code must match"):
            self._call_command(tenant_code="ymath")

    def test_rejects_invalid_scenario_suffix_before_mutation(self):
        for tenant_code in (
            "qa-ymath-realuse-",
            "qa-ymath-realuse-invalid_suffix",
            "qa-ymath-realuse-invalid.suffix",
        ):
            with self.subTest(tenant_code=tenant_code):
                with self.assertRaisesMessage(CommandError, "tenant-code must match"):
                    self._call_command(tenant_code=tenant_code)
                self.assertFalse(Tenant.objects.filter(code=tenant_code).exists())

    def test_login_uat_creates_secret_free_ten_by_ten_by_ten_manifest(self):
        out = StringIO()
        secret = "scenario-test-password"
        with patch.dict(
            os.environ,
            {"YMATH_REALUSE_SCENARIO_PASSWORD": secret},
        ):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=out,
                tenant_code="qa-ymath-realuse-login-uat",
                session_count=1,
                login_uat=True,
                reset=True,
            )

        payload = json.loads(out.getvalue().splitlines()[-1])
        manifest = payload["login_manifest"]
        accounts = manifest["accounts"]
        tenant = Tenant.objects.get(code="qa-ymath-realuse-login-uat")

        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["tenant_code"], tenant.code)
        self.assertEqual(manifest["account_count"], 30)
        self.assertEqual(len(accounts), 30)
        self.assertEqual(len({account["username"] for account in accounts}), 30)
        self.assertEqual(
            {role: sum(account["role"] == role for account in accounts) for role in ("student", "parent", "staff")},
            {"student": 10, "parent": 10, "staff": 10},
        )
        self.assertEqual(tenant.students.count(), 10)
        self.assertEqual(Parent.objects.filter(tenant=tenant).count(), 10)
        self.assertEqual(Staff.objects.filter(tenant=tenant).count(), 10)
        self.assertEqual(
            TenantMembership.objects.filter(tenant=tenant, role="student", is_active=True).count(),
            10,
        )
        self.assertEqual(
            TenantMembership.objects.filter(tenant=tenant, role="parent", is_active=True).count(),
            10,
        )
        self.assertEqual(
            TenantMembership.objects.filter(
                tenant=tenant,
                role="staff",
                is_active=True,
            ).count(),
            10,
        )
        self.assertEqual(
            TenantMembership.objects.filter(tenant=tenant, role="admin", is_active=True).count(),
            1,
        )
        self.assertNotIn(secret, out.getvalue())
        self.assertTrue(all(set(account) == {"role", "username", "landing_path"} for account in accounts))

        expected_users = {}
        for student in tenant.students.select_related("user"):
            expected_users[("student", user_display_username(student.user))] = student.user
        for manifest_parent in Parent.objects.filter(tenant=tenant).select_related("user"):
            expected_users[("parent", str(manifest_parent.phone))] = manifest_parent.user
        for manifest_staff in Staff.objects.filter(tenant=tenant).select_related("user"):
            expected_users[("staff", user_display_username(manifest_staff.user))] = manifest_staff.user

        class RequestStub:
            META = {}
            data = {}

            @staticmethod
            def get_host():
                return "api.hakwonplus.com"

        for account in accounts:
            serializer = TenantAwareTokenObtainPairSerializer(
                data={
                    "tenant_code": tenant.code,
                    "username": account["username"],
                    "password": secret,
                },
                context={"request": RequestStub()},
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            access = AccessToken(serializer.validated_data["access"])
            expected_user = expected_users[(account["role"], account["username"])]
            self.assertEqual(str(access[api_settings.USER_ID_CLAIM]), str(expected_user.id))

        parent = Parent.objects.get(tenant=tenant, phone="01099000001")
        self.assertEqual(parent.students.count(), 1)
        self.assertTrue(parent.user.check_password(secret))
        self.assertFalse(parent.user.must_change_password)
        self.assertEqual(parent.user.token_version, 1)

        first_student = tenant.students.get(name="검증학생 01")
        self.assertTrue(first_student.user.check_password(secret))
        self.assertFalse(first_student.user.must_change_password)
        self.assertEqual(first_student.user.token_version, 1)

        first_staff = Staff.objects.get(tenant=tenant, name="로그인 검증 직원 01")
        self.assertTrue(first_staff.user.check_password(secret))
        self.assertFalse(first_staff.user.must_change_password)
        self.assertEqual(first_staff.user.token_version, 1)
        self.assertEqual(
            TenantMembership.objects.get(tenant=tenant, user=first_staff.user).role,
            "staff",
        )

        tenant_id = tenant.id
        user_ids = list(tenant.users.values_list("id", flat=True))
        cleanup_out = StringIO()
        with patch.dict(os.environ, {}, clear=True):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=cleanup_out,
                tenant_code=tenant.code,
                destroy=True,
            )
        cleanup_payload = json.loads(cleanup_out.getvalue().splitlines()[-1])
        self.assertEqual(cleanup_payload["remaining"], {"tenants": 0, "users": 0})
        self.assertEqual(cleanup_payload["deleted"]["parents"], 10)
        self.assertEqual(cleanup_payload["deleted"]["staffs"], 10)
        self.assertFalse(Tenant.objects.filter(id=tenant_id).exists())
        self.assertFalse(get_user_model().objects.filter(id__in=user_ids).exists())

    def test_login_uat_requires_reset_when_tenant_already_exists(self):
        Tenant.objects.create(code="qa-ymath-realuse-login-existing", name="existing")

        with self.assertRaisesMessage(CommandError, "--reset"):
            self._call_command(
                tenant_code="qa-ymath-realuse-login-existing",
                login_uat=True,
            )

        self.assertEqual(Tenant.objects.filter(code="qa-ymath-realuse-login-existing").count(), 1)

    def test_case_variant_tenant_blocks_setup_and_destroy_without_mutation(self):
        upper_code = "QA-YMATH-REALUSE-CASE-VARIANT"
        lower_code = upper_code.lower()
        existing = Tenant.objects.create(code=upper_code, name="preserve case variant")

        with self.assertRaisesMessage(CommandError, "case-variant"):
            self._call_command(
                tenant_code=lower_code,
                login_uat=True,
                reset=True,
            )
        self.assertTrue(Tenant.objects.filter(id=existing.id, code=upper_code).exists())
        self.assertFalse(Tenant.objects.filter(code=lower_code).exists())

        with self.assertRaisesMessage(CommandError, "case-variant"):
            with patch.dict(os.environ, {}, clear=True):
                call_command(
                    "setup_ymath_realuse_scenario",
                    tenant_code=lower_code,
                    destroy=True,
                )
        self.assertTrue(Tenant.objects.filter(id=existing.id, code=upper_code).exists())
        self.assertFalse(Tenant.objects.filter(code=lower_code).exists())

    def test_rejects_empty_or_reserved_teacher_username_before_mutation(self):
        for username in ("", "   ", "ymath-qa-student-01", "YMATH-QA-STAFF-10", "YMATH-QA-ORGANIZATION-OWNER"):
            tenant_code = "qa-ymath-realuse-invalid-" + str(len(username))
            with self.subTest(username=username):
                with self.assertRaises(CommandError):
                    self._call_command(
                        tenant_code=tenant_code,
                        teacher_username=username,
                        login_uat=True,
                        reset=True,
                    )
                self.assertFalse(Tenant.objects.filter(code=tenant_code).exists())

    def test_rejects_teacher_collision_with_dynamic_parent_login_before_mutation(self):
        tenant_code = "qa-ymath-realuse-parent-teacher-collision"
        with self.assertRaisesMessage(CommandError, "generated parent login identifier"):
            self._call_command(
                tenant_code=tenant_code,
                teacher_username="01099000001",
                login_uat=True,
                reset=True,
            )
        self.assertFalse(Tenant.objects.filter(code=tenant_code).exists())

    def test_reused_user_password_uses_password_service_token_version(self):
        tenant = Tenant.objects.create(code="qa-ymath-realuse-reused-user", name="reuse")
        user = Command._ensure_user(
            tenant=tenant,
            login_username="ymath-qa-student-01",
            password="first-password",
            name="학생",
            is_staff=False,
        )
        first_version = user.token_version

        reused = Command._ensure_user(
            tenant=tenant,
            login_username="ymath-qa-student-01",
            password="second-password",
            name="학생",
            is_staff=False,
        )

        self.assertTrue(reused.check_password("second-password"))
        self.assertEqual(reused.token_version, first_version + 1)
        self.assertFalse(reused.must_change_password)

    def test_login_uat_reset_rolls_back_old_tenant_on_mid_build_error(self):
        tenant_code = "qa-ymath-realuse-login-rollback"
        self._call_command(tenant_code=tenant_code)
        original = Command._ensure_user

        def fail_during_staff_creation(**kwargs):
            if kwargs["login_username"] == "ymath-qa-staff-05":
                raise RuntimeError("forced mid-build failure")
            return original(**kwargs)

        with patch.object(Command, "_ensure_user", side_effect=fail_during_staff_creation):
            with self.assertRaisesMessage(RuntimeError, "forced mid-build failure"):
                self._call_command(
                    tenant_code=tenant_code,
                    login_uat=True,
                    reset=True,
                )

        tenant = Tenant.objects.get(code=tenant_code)
        self.assertEqual(tenant.students.count(), 2)
        self.assertEqual(Parent.objects.filter(tenant=tenant).count(), 0)
        self.assertEqual(Staff.objects.filter(tenant=tenant).count(), 0)

    def test_destroy_removes_exact_scenario_tenant_and_users_without_password(self):
        self._call_command()
        tenant = Tenant.objects.get(code="qa-ymath-realuse-20260805")
        tenant_id = tenant.id
        user_ids = list(tenant.users.values_list("id", flat=True))
        out = StringIO()

        with patch.dict(os.environ, {}, clear=True):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=out,
                tenant_code="qa-ymath-realuse-20260805",
                destroy=True,
            )

        self.assertIn("YMATH_REALUSE_SCENARIO_DESTROYED", out.getvalue())
        self.assertIn('"remaining": {"tenants": 0, "users": 0}', out.getvalue())
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["deleted"]["clinic_mock_receipts"], 0)
        self.assertFalse(Tenant.objects.filter(id=tenant_id).exists())
        self.assertFalse(get_user_model().objects.filter(id__in=user_ids).exists())

    def test_clinic_mock_receipt_cleanup_is_scoped_atomic_and_retryable(self):
        from apps.core.management.commands import setup_ymath_realuse_scenario as scenario
        from apps.domains.messaging.security import build_recipient_fingerprint, redact_terminal_delivery_payload
        from apps.domains.messaging.services.queue_service import build_enqueued_business_key
        from apps.domains.students.models import Student
        from apps.domains.students.services.lifecycle import permanently_delete_students, soft_delete_student

        owner = Tenant.objects.create(code=scenario.DEVELOPMENT_MESSAGING_OWNER_CODE,
                                      name=scenario.DEVELOPMENT_MESSAGING_OWNER_NAME)
        foreign_code = "qa-ymath-realuse-foreign-clinic-receipts"
        self._call_command(tenant_code=foreign_code, student_count=1, session_count=1)
        foreign = Tenant.objects.get(code=foreign_code)
        foreign_student = Student.objects.get(tenant=foreign)
        for index, action in enumerate(("destroy", "reset"), start=1):
            with self.subTest(action=action):
                code = f"qa-ymath-realuse-clinic-{action}"
                self._call_command(tenant_code=code, student_count=1, session_count=1)
                source = Tenant.objects.get(code=code)
                student = Student.objects.get(tenant=source)
                student.phone = f"0109500000{index}"
                student.uses_identifier = False
                student.save(update_fields=["phone", "uses_identifier"])
                trigger = "clinic_reservation_created" if action == "destroy" else "clinic_cancelled"
                origin = f"clinic_participant:{index}"
                fingerprint = build_recipient_fingerprint(student.phone)
                payload = {"tenant_id": owner.pk, "source_tenant_id": source.pk, "message_mode": "alimtalk",
                           "event_type": trigger, "origin_id": origin, "origin_type": f"clinic.{trigger}",
                           "occurrence_key": f"{trigger}:{origin}", "target_type": "student", "target_id": student.pk,
                           "recipient_fingerprint": fingerprint, "to": student.phone}
                with (override_settings(OWNER_TENANT_ID=owner.pk, SOLAPI_KAKAO_PF_ID="development-mock-pfid"),
                      patch.dict(os.environ, {"SOLAPI_MOCK": "true", "ACADEMY_RUNTIME_ENV": "development"})):
                    business_key = build_enqueued_business_key(tenant_id=source.pk, payload=payload)
                    target = redact_terminal_delivery_payload(trigger=trigger, payload=payload)
                self.assertIn("qa_clinic_route_proof", target)
                self.assertNotIn("to", target)
                with patch.dict(os.environ, {"ACADEMY_RUNTIME_ENV": "production", "SOLAPI_MOCK": "false"}):
                    legacy = redact_terminal_delivery_payload(trigger=trigger, payload=payload)
                    self.assertEqual(legacy, {key: value for key, value in target.items() if key != "qa_clinic_route_proof"})
                identity = dict(origin_id=origin, origin_type=f"clinic.{trigger}",
                                business_idempotency_key=business_key, recipient_fingerprint=fingerprint)
                box = ScheduledNotification.objects.create(
                    tenant=source, trigger=trigger, send_at=timezone.now(), status="sent", payload=target, **identity,
                )
                owned = NotificationLog.objects.create(
                    tenant=owner, source_tenant=source, notification_type=trigger, status="sent", success=True,
                    target_type="student", target_id=str(student.pk), message_mode="alimtalk",
                    provider_message_id=f"mock-{index:012x}", **identity,
                )
                manual = NotificationLog.objects.create(
                    tenant=owner, source_tenant=source, notification_type=trigger,
                    origin_type="manual_send", message_body="QA 교직원 작성 안내",
                )
                historical = NotificationLog.objects.create(tenant=owner, origin_type=identity["origin_type"])
                other = NotificationLog.objects.create(tenant=owner, source_tenant=foreign, origin_type=identity["origin_type"])
                guards = (manual.pk, historical.pk, other.pk)
                options = {action: True, "tenant_code": code, "student_count": 1, "session_count": 1}
                with override_settings(OWNER_TENANT_ID=owner.pk):
                    with override_settings(OWNER_TENANT_ID=foreign.pk):
                        with self.assertRaisesRegex(CommandError, "receipt owner"):
                            self._call_command(**options)
                    with transaction.atomic():
                        NotificationLog.objects.filter(pk=owned.pk).delete()
                        with self.assertRaisesRegex(CommandError, "inventories differ"):
                            self._call_command(**options)
                        self.assertTrue(ScheduledNotification.objects.filter(pk=box.pk, tenant=source).exists())
                        transaction.set_rollback(True)
                    with transaction.atomic():
                        changed_origin = f"{origin}:another-event"
                        ScheduledNotification.objects.filter(pk=box.pk).update(origin_id=changed_origin)
                        NotificationLog.objects.filter(pk=owned.pk).update(origin_id=changed_origin)
                        with self.assertRaisesRegex(CommandError, "original delivery payload"):
                            self._call_command(**options)
                        self.assertTrue(NotificationLog.objects.filter(pk=owned.pk, source_tenant=source).exists())
                        self.assertTrue(ScheduledNotification.objects.filter(pk=box.pk, tenant=source).exists())
                        transaction.set_rollback(True)
                    for bad_id in (foreign_student.pk, 99999999):
                        with transaction.atomic():
                            ScheduledNotification.objects.filter(pk=box.pk).update(payload={**target, "target_id": str(bad_id)})
                            NotificationLog.objects.filter(pk=owned.pk).update(target_id=str(bad_id))
                            with self.assertRaisesRegex(CommandError, "original development clinic recipient"):
                                self._call_command(**options)
                            self.assertTrue(Tenant.objects.filter(pk=source.pk).exists())
                            transaction.set_rollback(True)
                    with transaction.atomic():
                        OpsAuditLog.objects.filter(target_tenant=source, action=scenario.SCENARIO_PROVENANCE_ACTION).delete()
                        with self.assertRaisesRegex(CommandError, "scenario seal"):
                            self._call_command(**options)
                        transaction.set_rollback(True)
                    box.payload = {**target, "target_id": index + 10}
                    box.save(update_fields=["payload"])
                    with self.assertRaisesRegex(CommandError, "source outbox"):
                        self._call_command(**options)
                    self.assertTrue(NotificationLog.objects.filter(pk=owned.pk, source_tenant=source).exists())
                    box.payload = target
                    box.save(update_fields=["payload"])
                    if action == "destroy":
                        soft_delete_student(student, tenant=source)
                        permanently_delete_students(tenant=source, student_ids=[student.pk])
                        self.assertFalse(Student._base_manager.filter(pk=student.pk).exists())
                    else:
                        # Older receipts have no route proof and use the still-owned contact.
                        box.payload.pop("qa_clinic_route_proof")
                        box.save(update_fields=["payload"])
                    with patch.object(Tenant, "delete", side_effect=RuntimeError("injected after receipt deletion")):
                        with self.assertRaisesRegex(RuntimeError, "after receipt deletion"):
                            self._call_command(**options)
                    self.assertTrue(NotificationLog.objects.filter(pk=owned.pk, source_tenant=source).exists())
                    output = self._call_command(**options)
                    if action == "destroy":
                        self.assertEqual(json.loads(output.splitlines()[-1])["deleted"]["clinic_mock_receipts"], 1)
                        self._call_command(**options)
                    else:
                        reset_line = next(line for line in output.splitlines() if line.startswith("Deleted isolated"))
                        self.assertEqual(json.loads(reset_line.split(": ", 1)[1])["clinic_mock_receipts"], 1)
                self.assertFalse(Tenant.objects.filter(pk=source.pk).exists())
                self.assertFalse(NotificationLog.objects.filter(pk=owned.pk).exists())
                self.assertFalse(ScheduledNotification.objects.filter(pk=box.pk).exists())
                self.assertEqual(NotificationLog.objects.filter(pk__in=guards).count(), len(guards))
                manual.refresh_from_db()
                self.assertEqual(manual.message_body, "QA 교직원 작성 안내")
                other.refresh_from_db()
                self.assertEqual(other.source_tenant_id, foreign.pk)

    def test_destroy_after_clinic_teacher_retirement_requires_original_signature_and_exclusive_scope(self):
        from apps.core.management.commands import setup_ymath_realuse_scenario as scenario
        from apps.core.services.tenant_access import deactivate_tenant_membership
        from apps.domains.messaging.security import build_recipient_fingerprint, redact_terminal_delivery_payload
        from apps.domains.messaging.services.queue_service import build_enqueued_business_key

        owner = Tenant.objects.create(code=scenario.DEVELOPMENT_MESSAGING_OWNER_CODE,
                                      name=scenario.DEVELOPMENT_MESSAGING_OWNER_NAME)
        code = "qa-ymath-realuse-retired-teacher"
        self._call_command(tenant_code=code)
        tenant = Tenant.objects.get(code=code)
        User = get_user_model()
        teacher = User.objects.create(tenant=tenant, username=f"t{tenant.pk}_qa-teacher", phone="01095000001")
        TenantMembership.objects.create(tenant=tenant, user=teacher, role="teacher")
        trigger, origin = "clinic_reservation_created", "clinic_participant:12"
        fp = build_recipient_fingerprint(teacher.phone)
        payload = {"tenant_id": owner.pk, "source_tenant_id": tenant.pk, "message_mode": "alimtalk",
                   "event_type": trigger, "origin_type": f"clinic.{trigger}", "origin_id": origin,
                   "occurrence_key": f"{trigger}:{origin}", "target_type": "clinic_teacher", "target_id": teacher.pk,
                   "recipient_fingerprint": fp, "to": teacher.phone}
        with (override_settings(OWNER_TENANT_ID=owner.pk, SOLAPI_KAKAO_PF_ID="development-mock-pfid"),
              patch.dict(os.environ, {"SOLAPI_MOCK": "true", "ACADEMY_RUNTIME_ENV": "development"})):
            key = build_enqueued_business_key(tenant_id=tenant.pk, payload=payload)
            redacted = redact_terminal_delivery_payload(trigger=trigger, payload=payload)
            identity = dict(business_idempotency_key=key, recipient_fingerprint=fp,
                            origin_type=payload["origin_type"], origin_id=origin)
            box = ScheduledNotification.objects.create(tenant=tenant, trigger=trigger, send_at=timezone.now(),
                                                      status="sent", payload=redacted, **identity)
            receipt = NotificationLog.objects.create(
                tenant=owner, source_tenant=tenant, notification_type=trigger, status="sent", success=True,
                target_type="clinic_teacher", target_id=str(teacher.pk), message_mode="alimtalk",
                provider_message_id="mock-000000000001", **identity,
            )
            deactivate_tenant_membership(user=teacher, tenant=tenant, allowed_roles=("teacher",))
            teacher.refresh_from_db()
            self.assertFalse(teacher.is_active)
            self.assertIsNone(teacher.tenant_id)
            own_audit = OpsAuditLog.objects.create(action="qa.retirement", target_tenant=tenant, target_user=teacher)
            for change, message in (
                (lambda: TenantMembership.objects.create(tenant=owner, user=teacher, role="staff", is_active=False),
                 "ownership is ambiguous"),
                (lambda: ScheduledNotification.objects.filter(pk=box.pk).update(
                    payload={**redacted, "qa_clinic_route_proof": "invalid"}), "original development clinic recipient"),
                (lambda: OpsAuditLog.objects.create(action="foreign", target_user=teacher, target_tenant=owner),
                 "references outside"),
            ):
                with transaction.atomic():
                    change()
                    with self.assertRaisesRegex(CommandError, message):
                        self._call_command(tenant_code=code, destroy=True)
                    self.assertTrue(NotificationLog.objects.filter(pk=receipt.pk, source_tenant=tenant).exists())
                    self.assertTrue(User.objects.filter(pk=teacher.pk).exists())
                    transaction.set_rollback(True)
            result = json.loads(self._call_command(tenant_code=code, destroy=True).splitlines()[-1])
            self.assertEqual(result["deleted"]["retired_staff_users"], 1)
            self.assertEqual(result["deleted"]["clinic_mock_receipts"], 1)
            self.assertFalse(User.objects.filter(pk=teacher.pk).exists())
            self.assertFalse(NotificationLog.objects.filter(pk=receipt.pk).exists())
            own_audit.refresh_from_db()
            self.assertIsNone(own_audit.target_user_id)
            self.assertEqual(result["remaining"], {"tenants": 0, "users": 0})
            self.assertIn("YMATH_REALUSE_SCENARIO_ABSENT", self._call_command(tenant_code=code, destroy=True))

    def _payroll_cleanup_graph(self, code, *, scenario=True):
        if scenario:
            self._call_command(tenant_code=code, student_count=1, session_count=1)
            tenant = Tenant.objects.get(code=code)
            user = tenant.users.order_by("id").first()
        else:
            tenant = Tenant.objects.create(code=code, name="Preserved payroll fixture")
            user = get_user_model().objects.create_user(
                tenant=tenant, username=f"t{tenant.id}_payroll", password="test-payroll-password",
            )
        staff = Staff.objects.create(tenant=tenant, user=user, name="QA payroll staff")
        work_type = WorkType.objects.create(tenant=tenant, name="QA work", base_hourly_wage=15000)
        assignment = StaffWorkType.objects.create(tenant=tenant, staff=staff, work_type=work_type)
        record = WorkRecord.objects.create(
            tenant=tenant, staff=staff, work_type=work_type, date=date(2026, 9, 13),
            start_time=datetime_time(9), end_time=datetime_time(13), break_minutes=30,
            resolved_hourly_wage=15000, work_hours=Decimal("3.50"), amount=52500,
            is_manually_edited=True,
        )
        expense = ExpenseRecord.objects.create(
            tenant=tenant, staff=staff, date=record.date, title="QA expense", amount=15000,
            status="APPROVED", approved_by=user,
        )
        lock = WorkMonthLock.objects.create(
            tenant=tenant, staff=staff, year=2026, month=9, locked_by=user,
        )
        snapshot = PayrollSnapshot.objects.create(
            tenant=tenant, staff=staff, year=2026, month=9, work_hours=Decimal("3.50"),
            work_amount=52500, approved_expense_amount=15000, total_amount=67500,
            generated_by=user,
        )
        token = OutstandingToken.objects.get(jti=RefreshToken.for_user(user)["jti"])
        rows = [tenant, user, staff, work_type, assignment, record, expense, lock, snapshot, token]
        if scenario:
            rows.append(OpsAuditLog.objects.create(
                actor_user=user, target_user=user, target_tenant=tenant,
                action="student_activity.screen_view",
            ))
        return {"tenant": tenant, "staff": staff, "work_type": work_type, "record": record, "rows": rows}

    def _payroll_cleanup_state(self, graph):
        return [list(type(row).objects.filter(pk=row.pk).values()) for row in graph["rows"]]

    def test_payroll_cleanup_destroy_removes_full_owned_graph_and_preserves_foreign(self):
        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-destroy")
        foreign = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-foreign")
        historical = self._payroll_cleanup_graph("historical-payroll", scenario=False)
        foreign_before = self._payroll_cleanup_state(foreign)
        historical_before = self._payroll_cleanup_state(historical)
        user_ids = list(owned["tenant"].users.values_list("id", flat=True))
        out = StringIO()
        call_command("setup_ymath_realuse_scenario", tenant_code=owned["tenant"].code, destroy=True, stdout=out)
        payload = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(payload["deleted"]["work_records"], 1)
        self.assertEqual(payload["remaining"], {"tenants": 0, "users": 0})
        self.assertEqual(payload["residue"], {"activity_audits": 0, "outstanding_tokens": 0})
        self.assertEqual(self._payroll_cleanup_state(owned), [[] for _ in owned["rows"]])
        self.assertFalse(get_user_model().objects.filter(pk__in=user_ids).exists())
        self.assertEqual(self._payroll_cleanup_state(foreign), foreign_before)
        self.assertEqual(self._payroll_cleanup_state(historical), historical_before)

    def test_payroll_cleanup_reset_replaces_owned_graph_and_preserves_foreign(self):
        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-reset")
        foreign = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-reset-foreign")
        foreign_before = self._payroll_cleanup_state(foreign)
        self._call_command(tenant_code=owned["tenant"].code, reset=True, student_count=1, session_count=1)
        rebuilt = Tenant.objects.get(code=owned["tenant"].code)
        self.assertNotEqual(rebuilt.pk, owned["tenant"].pk)
        self.assertEqual(rebuilt.students.count(), 1)
        self.assertEqual(self._payroll_cleanup_state(owned), [[] for _ in owned["rows"]])
        self.assertEqual(self._payroll_cleanup_state(foreign), foreign_before)

    def test_payroll_cleanup_destroy_failure_after_predelete_rolls_back_everything(self):
        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-delete-rollback")
        before = self._payroll_cleanup_state(owned)

        def fail_tenant_delete(tenant, *args, **kwargs):
            self.assertFalse(WorkRecord.objects.filter(tenant=tenant).exists())
            self.assertFalse(OutstandingToken.objects.filter(user__tenant=tenant).exists())
            raise RuntimeError("forced after payroll predelete")

        with patch.object(Tenant, "delete", fail_tenant_delete), self.assertRaisesMessage(
            RuntimeError, "forced after payroll predelete",
        ):
            call_command("setup_ymath_realuse_scenario", tenant_code=owned["tenant"].code, destroy=True, stdout=StringIO())
        self.assertEqual(self._payroll_cleanup_state(owned), before)

    def test_payroll_cleanup_reset_rebuild_failure_restores_original_graph(self):
        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-rebuild-rollback")
        before = self._payroll_cleanup_state(owned)

        def fail_rebuild(**kwargs):
            self.assertFalse(WorkRecord.objects.filter(pk=owned["record"].pk).exists())
            self.assertFalse(Tenant.objects.filter(pk=owned["tenant"].pk).exists())
            raise RuntimeError("forced payroll rebuild failure")

        with patch.object(Command, "_ensure_user", side_effect=fail_rebuild), self.assertRaisesMessage(
            RuntimeError, "forced payroll rebuild failure",
        ):
            self._call_command(tenant_code=owned["tenant"].code, reset=True)
        self.assertEqual(self._payroll_cleanup_state(owned), before)

    def test_payroll_cleanup_refuses_cross_tenant_records_in_both_directions(self):
        for mode in ("destroy", "reset"):
            for direction in ("outgoing", "incoming"):
                for relation in ("staff", "work_type"):
                    with self.subTest(mode=mode, direction=direction, relation=relation), transaction.atomic():
                        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-cross-owned")
                        foreign = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-cross-foreign")
                        source, target = (owned, foreign) if direction == "outgoing" else (foreign, owned)
                        WorkRecord.objects.filter(pk=source["record"].pk).update(**{relation: target[relation]})
                        owned_before = self._payroll_cleanup_state(owned)
                        foreign_before = self._payroll_cleanup_state(foreign)
                        with self.assertRaisesMessage(CommandError, "Cross-tenant payroll"):
                            self._call_command(tenant_code=owned["tenant"].code, **{mode: True})
                        self.assertEqual(self._payroll_cleanup_state(owned), owned_before)
                        self.assertEqual(self._payroll_cleanup_state(foreign), foreign_before)
                        transaction.set_rollback(True)

    def test_payroll_cleanup_refuses_cross_tenant_payroll_children_before_any_delete(self):
        payroll_relations = (
            (StaffWorkType, ("staff", "work_type")),
            (ExpenseRecord, ("staff",)),
            (WorkMonthLock, ("staff",)),
            (PayrollSnapshot, ("staff",)),
        )
        for mode in ("destroy", "reset"):
            for model, relations in payroll_relations:
                for direction in ("outgoing", "incoming"):
                    for relation in relations:
                        with self.subTest(mode=mode, model=model.__name__, direction=direction, relation=relation), transaction.atomic():
                            owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-child-owned")
                            foreign = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-child-foreign")
                            source, target = (owned, foreign) if direction == "outgoing" else (foreign, owned)
                            child = next(row for row in source["rows"] if isinstance(row, model))
                            model.objects.filter(pk=child.pk).update(**{relation: target[relation]})
                            before = [self._payroll_cleanup_state(graph) for graph in (owned, foreign)]
                            with patch.object(Command, "_cleanup_ephemeral_evidence", wraps=Command._cleanup_ephemeral_evidence) as cleanup:
                                with self.assertRaisesMessage(CommandError, "Cross-tenant payroll"):
                                    self._call_command(tenant_code=owned["tenant"].code, **{mode: True})
                                cleanup.assert_not_called()
                            self.assertEqual([self._payroll_cleanup_state(graph) for graph in (owned, foreign)], before)
                            transaction.set_rollback(True)

    def test_payroll_cleanup_rejects_non_qa_or_production_runtime_without_writes(self):
        historical = self._payroll_cleanup_graph("historical-payroll-guard", scenario=False)
        owned = self._payroll_cleanup_graph("qa-ymath-realuse-payroll-runtime-guard")
        before = [self._payroll_cleanup_state(graph) for graph in (historical, owned)]
        with self.assertRaisesMessage(CommandError, "tenant-code"):
            self._call_command(tenant_code=historical["tenant"].code, destroy=True)
        with override_settings(R2_AI_BUCKET="academy-ai"), self.assertRaisesMessage(CommandError, "isolated development"):
            self._call_command(tenant_code=owned["tenant"].code, destroy=True)
        self.assertEqual([self._payroll_cleanup_state(graph) for graph in (historical, owned)], before)

    def test_payroll_cleanup_does_not_relax_product_work_type_protection(self):
        historical = self._payroll_cleanup_graph("historical-work-type-protect", scenario=False)
        before = self._payroll_cleanup_state(historical)
        with self.assertRaises(ProtectedError):
            historical["work_type"].delete()
        self.assertEqual(self._payroll_cleanup_state(historical), before)

    def test_destroy_removes_only_owned_tokens_and_activity_audits_preserving_seal(self):
        tenant_code = "qa-ymath-realuse-owned-evidence"
        self._call_command(tenant_code=tenant_code)
        tenant = Tenant.objects.get(code=tenant_code)
        owned_users = list(tenant.users.order_by("id"))
        owned_token_ids = [RefreshToken.for_user(user)["jti"] for user in owned_users]

        other_tenant = Tenant.objects.create(code="other-evidence-tenant", name="Other")
        other_user = get_user_model().objects.create_user(
            username="other-evidence-user",
            password="other-password",
            tenant=other_tenant,
        )
        other_token_id = RefreshToken.for_user(other_user)["jti"]

        seal = OpsAuditLog.objects.create(
            actor_username="frontend-release-runner",
            action="development.qa.setup",
            target_tenant=tenant,
            payload={"tenant_code": tenant_code, "tenant_id": tenant.id, "owner_sha256": "a" * 64},
        )
        owned_activity_ids = [
            OpsAuditLog.objects.create(
                actor_user=user,
                actor_username=user.username,
                action=action,
                target_tenant=tenant,
                target_user=user,
                payload={"screen_id": "student.dashboard.home"},
            ).id
            for user, action in zip(
                owned_users[:2],
                ("student_activity.login", "student_activity.screen_view"),
                strict=True,
            )
        ]
        owned_activity_ids += [
            OpsAuditLog.objects.create(
                actor_user=owned_users[1],
                actor_username=owned_users[1].username,
                action=action,
                target_tenant=tenant,
                target_user=owned_users[0],
            ).id
            for action in (
                "student_support_view.start",
                "student_support_view.end",
                "student_support.action",
                "video.review_watch.allowance.update",
            )
        ]
        owned_activity_ids += [
            OpsAuditLog.objects.create(action="student.initial_accounts", target_tenant=tenant,
                                       target_user=owned_users[0]).pk,
            OpsAuditLog.objects.create(action="student.initial_password_repair", target_tenant=tenant,
                                       actor_user=owned_users[1]).pk,
        ]
        foreign_actor_audit = OpsAuditLog.objects.create(
            actor_user=other_user,
            actor_username=other_user.username,
            action="video.review_watch.allowance.update",
            target_tenant=tenant,
            target_user=owned_users[0],
        )
        outside_window_audit = OpsAuditLog.objects.create(
            actor_user=owned_users[0],
            actor_username=owned_users[0].username,
            action="student_activity.screen_view",
            target_tenant=tenant,
            target_user=owned_users[0],
        )
        OpsAuditLog.objects.filter(id=outside_window_audit.id).update(
            created_at=seal.created_at - timedelta(seconds=1)
        )

        out = StringIO()
        with patch.dict(os.environ, {}, clear=True):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=out,
                tenant_code=tenant_code,
                destroy=True,
            )
        payload = json.loads(out.getvalue().splitlines()[-1])

        self.assertFalse(OutstandingToken.objects.filter(jti__in=owned_token_ids).exists())
        self.assertTrue(OutstandingToken.objects.filter(jti=other_token_id).exists())
        self.assertFalse(OpsAuditLog.objects.filter(id__in=owned_activity_ids).exists())
        self.assertTrue(OpsAuditLog.objects.filter(id=foreign_actor_audit.id).exists())
        self.assertTrue(OpsAuditLog.objects.filter(id=outside_window_audit.id).exists())
        self.assertTrue(OpsAuditLog.objects.filter(id=seal.id, action="development.qa.setup").exists())
        self.assertTrue(
            OpsAuditLog.objects.filter(
                action="development.qa.scenario",
                target_tenant__isnull=True,
                payload__tenant_code=tenant_code,
            ).exists()
        )
        self.assertEqual(
            payload["residue"],
            {"activity_audits": 0, "outstanding_tokens": 0},
        )

    def test_destroy_fails_closed_when_activity_has_no_setup_ownership_seal(self):
        tenant_code = "qa-ymath-realuse-unsealed-evidence"
        self._call_command(tenant_code=tenant_code)
        tenant = Tenant.objects.get(code=tenant_code)
        user = tenant.users.order_by("id").first()
        token_id = RefreshToken.for_user(user)["jti"]
        OpsAuditLog.objects.filter(
            action="development.qa.scenario",
            target_tenant=tenant,
        ).delete()
        activity = OpsAuditLog.objects.create(
            actor_user=user,
            actor_username=user.username,
            action="student_activity.screen_view",
            target_tenant=tenant,
            target_user=user,
        )

        with patch.dict(os.environ, {}, clear=True), self.assertRaisesMessage(
            CommandError,
            "exact QA ownership provenance seal",
        ):
            call_command(
                "setup_ymath_realuse_scenario",
                tenant_code=tenant_code,
                destroy=True,
            )

        self.assertTrue(Tenant.objects.filter(id=tenant.id).exists())
        self.assertTrue(OutstandingToken.objects.filter(jti=token_id).exists())
        self.assertTrue(OpsAuditLog.objects.filter(id=activity.id).exists())

    def test_non_database_residue_uses_only_exact_prefix_process_and_listener_boundaries(self):
        tenant_id = 712
        tenant_code = "qa-ymath-realuse-residue"
        exact_prefixes = (
            f"tenants/{tenant_id}/",
            f"excel/{tenant_id}/",
            f"tenant-logos/{tenant_id}/",
            f"landing/{tenant_id}/assets/",
            f"landing-public/reviews/{tenant_id}/",
            f"landing-public/resources/{tenant_id}/",
            f"matchup-showcase-snapshots/tenant_{tenant_id}/",
            f"exports/{tenant_id}/",
        )
        requests = []
        client = Mock()

        def list_objects_v2(**kwargs):
            requests.append(kwargs)
            if kwargs["Prefix"] == exact_prefixes[0] and "ContinuationToken" not in kwargs:
                return {"Contents": [{"Key": "one"}], "IsTruncated": True, "NextContinuationToken": "next"}
            if kwargs.get("ContinuationToken") == "next":
                return {"Contents": [{"Key": "two"}], "IsTruncated": False}
            return {"Contents": [], "IsTruncated": False}

        client.list_objects_v2.side_effect = list_objects_v2
        owned_pid = str(os.getpid() + 10_000)
        foreign_pid = str(os.getpid() + 10_001)

        class FakePath:
            def __init__(self, value):
                self.value = str(value)

            @property
            def name(self):
                return self.value.rsplit("/", 1)[-1]

            def __truediv__(self, child):
                return FakePath(f"{self.value}/{child}")

            def iterdir(self):
                self._assert_value("/proc")
                return [FakePath(f"/proc/{owned_pid}"), FakePath(f"/proc/{foreign_pid}")]

            def read_bytes(self):
                if self.value == f"/proc/{owned_pid}/environ":
                    return f"QA_TENANT={tenant_code}\0OTHER=value".encode()
                if self.value == f"/proc/{foreign_pid}/environ":
                    return b"QA_TENANT=foreign\0"
                raise AssertionError(f"Unexpected bytes path: {self.value}")

            def read_text(self):
                if self.value == "/proc/net/tcp":
                    return "header\n0: 0100007F:4650 00000000:0000 0A"
                if self.value == "/proc/net/tcp6":
                    return "header"
                raise AssertionError(f"Unexpected text path: {self.value}")

            def _assert_value(self, expected):
                if self.value != expected:
                    raise AssertionError(f"Expected {expected}, got {self.value}")

        with patch("boto3.client", return_value=client), patch(
            "apps.core.management.commands.setup_ymath_realuse_scenario.Path",
            FakePath,
        ):
            residue = Command._non_database_residue(tenant_id=tenant_id, tenant_code=tenant_code)
            no_tenant_residue = Command._non_database_residue(tenant_id=None, tenant_code=tenant_code)

        self.assertEqual(residue, {"listeners": 1, "processes": 1, "r2_objects": 2})
        self.assertEqual(no_tenant_residue, {"listeners": 1, "processes": 1, "r2_objects": 0})
        self.assertEqual([request["Prefix"] for request in requests], [exact_prefixes[0], *exact_prefixes])
        self.assertEqual(requests[1]["ContinuationToken"], "next")
        self.assertTrue(all(request["Bucket"] == "test-storage" for request in requests))

    def test_cleanup_qa_r2_objects_deletes_only_exact_tenant_prefixes_and_reads_back_zero(self):
        tenant_id = 712
        exact_prefixes = Command._qa_r2_prefixes(tenant_id)
        self.assertIn(f"exports/{tenant_id}/", exact_prefixes)
        landing_prefix = f"landing/{tenant_id}/assets/"
        asset = landing_prefix + "a" * 32 + ".webp"
        objects = {
            landing_prefix: [asset],
            exact_prefixes[0]: [f"{exact_prefixes[0]}one", f"{exact_prefixes[0]}two"],
            exact_prefixes[1]: [f"{exact_prefixes[1]}three"],
            f"exports/{tenant_id}/": [f"exports/{tenant_id}/payroll.xlsx"],
        }
        client = Mock()

        def list_objects_v2(**kwargs):
            return {
                "Contents": [{"Key": key} for key in objects.get(kwargs["Prefix"], [])],
                "IsTruncated": False,
            }

        def delete_objects(**kwargs):
            keys = [item["Key"] for item in kwargs["Delete"]["Objects"]]
            prefix = next(prefix for prefix in exact_prefixes if all(key.startswith(prefix) for key in keys))
            objects[prefix] = [key for key in objects.get(prefix, []) if key not in keys]
            return {"Deleted": [{"Key": key} for key in keys]}

        client.list_objects_v2.side_effect = list_objects_v2
        client.delete_objects.side_effect = delete_objects
        with patch("boto3.client", return_value=client):
            result = Command._cleanup_qa_r2_objects(tenant_id=tenant_id)

        self.assertEqual(result, {"deleted": 5, "remaining": 0})
        self.assertEqual(objects[landing_prefix], [])
        self.assertEqual(
            [call.kwargs["Prefix"] for call in client.list_objects_v2.call_args_list],
            [
                item for prefix in exact_prefixes
                for item in [prefix] * (2 if prefix in objects else 1)
            ],
        )
        deleted_keys = [
            item["Key"]
            for call in client.delete_objects.call_args_list
            for item in call.kwargs["Delete"]["Objects"]
        ]
        self.assertEqual(
            sorted(deleted_keys),
            sorted([
                f"{exact_prefixes[0]}one",
                f"{exact_prefixes[0]}two",
                f"{exact_prefixes[1]}three",
                f"exports/{tenant_id}/payroll.xlsx",
                asset,
            ]),
        )
        self.assertTrue(all(call.kwargs["Bucket"] == "test-storage" for call in client.delete_objects.call_args_list))

    @override_settings(
        R2_AI_BUCKET="academy-production-artifacts",
        R2_STORAGE_BUCKET="academy-production-artifacts",
        R2_EXCEL_BUCKET="academy-production-artifacts",
        R2_ADMIN_BUCKET="academy-production-artifacts",
        R2_VIDEO_BUCKET="academy-production-artifacts",
    )
    def test_cleanup_qa_r2_objects_refuses_non_isolated_runtime_before_client_creation(self):
        with patch("boto3.client") as client, self.assertRaisesMessage(
            CommandError,
            "isolated development or test",
        ):
            Command._cleanup_qa_r2_objects(tenant_id=712)

        client.assert_not_called()

    def test_destroy_is_idempotent_when_scenario_is_absent(self):
        out = StringIO()

        with patch.dict(os.environ, {}, clear=True):
            call_command(
                "setup_ymath_realuse_scenario",
                stdout=out,
                tenant_code="qa-ymath-realuse-20260805",
                destroy=True,
            )

        self.assertIn("YMATH_REALUSE_SCENARIO_ABSENT", out.getvalue())
        self.assertIn('"remaining": {"tenants": 0, "users": 0}', out.getvalue())

    def test_destroy_fails_closed_if_same_code_is_recreated_before_readback(self):
        tenant_code = "qa-ymath-realuse-destroy-race"
        self._call_command(tenant_code=tenant_code)
        original = Command._remaining_for_code

        def recreate_and_readback(code):
            Tenant.objects.create(code=code, name="raced replacement")
            return original(code)

        with patch.object(Command, "_remaining_for_code", side_effect=recreate_and_readback):
            with self.assertRaisesMessage(CommandError, "same-code"):
                with patch.dict(os.environ, {}, clear=True):
                    call_command(
                        "setup_ymath_realuse_scenario",
                        tenant_code=tenant_code,
                        destroy=True,
                    )

        self.assertEqual(Tenant.objects.filter(code=tenant_code).count(), 1)

    @override_settings(
        DATABASES={"default": {"NAME": "academy_api", "ENGINE": "django.db.backends.postgresql"}},
        R2_AI_BUCKET="academy-ai",
        R2_STORAGE_BUCKET="academy-storage",
        R2_EXCEL_BUCKET="academy-excel",
        R2_ADMIN_BUCKET="academy-admin",
    )
    def test_rejects_production_shaped_runtime(self):
        with self.assertRaisesMessage(CommandError, "isolated development"):
            self._call_command(login_uat=True)


class SetupYmathRealuseScenarioPostgresLockTests(TransactionTestCase):
    reset_sequences = True

    def test_development_messaging_baseline_bootstraps_exact_owner_and_sequence(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL development-owner sequence regression")

        self.assertFalse(Tenant.objects.exists())
        with (
            override_settings(
                OWNER_TENANT_ID=1,
                SOLAPI_KAKAO_PF_ID="development-mock-pfid",
            ),
            patch(
                "apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                return_value=True,
            ),
            patch.dict(os.environ, {"SOLAPI_MOCK": "true"}),
            transaction.atomic(),
        ):
            ensure_development_messaging_baseline()
            ensure_development_messaging_baseline()

        owner = Tenant.objects.get(pk=1)
        self.assertEqual(owner.code, "academy-development-owner")
        self.assertEqual(owner.name, "Academy Development Owner")
        self.assertTrue(owner.is_active)
        self.assertEqual(AutoSendConfig.objects.filter(tenant=owner).count(), 5)

        later = Tenant.objects.create(code="after-development-owner", name="Later tenant")
        self.assertGreater(later.pk, owner.pk)

    @staticmethod
    def _set_application_name(name):
        with connection.cursor() as cursor:
            cursor.execute("SET application_name = %s", [name])

    def _wait_for_advisory_lock(self, application_name, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT wait_event_type, wait_event
                    FROM pg_stat_activity
                    WHERE application_name = %s
                    """,
                    [application_name],
                )
                rows = cursor.fetchall()
            if any(event_type == "Lock" and event == "advisory" for event_type, event in rows):
                return
            time.sleep(0.05)
        self.fail(f"{application_name} did not enter a PostgreSQL advisory lock wait")

    @staticmethod
    def _call_full_command(*, tenant_code, stdout, destroy=False):
        kwargs = {
            "tenant_code": tenant_code,
            "stdout": stdout,
        }
        if destroy:
            kwargs["destroy"] = True
        else:
            kwargs.update({"login_uat": True, "session_count": 1})
        call_command("setup_ymath_realuse_scenario", **kwargs)

    def test_full_login_uat_commands_serialize_absent_setup_and_require_reset(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL advisory-lock regression")

        tenant_code = "qa-ymath-realuse-concurrent-full-setup"
        first_locked = threading.Event()
        second_started = threading.Event()
        allow_first_commit = threading.Event()
        errors: list[BaseException] = []
        outcomes = {}
        original_lock = Command._lock_tenant_code

        def coordinated_lock(code):
            original_lock(code)
            if threading.current_thread().name == "ymath-first-setup":
                first_locked.set()
                if not allow_first_commit.wait(30):
                    raise TimeoutError("first setup command was not released")

        def worker(name, application_name):
            close_old_connections()
            try:
                self._set_application_name(application_name)
                if name == "second":
                    second_started.set()
                out = StringIO()
                try:
                    self._call_full_command(tenant_code=tenant_code, stdout=out)
                    outcomes[name] = ("success", out.getvalue())
                except CommandError as error:
                    outcomes[name] = ("command_error", str(error))
                except BaseException as error:  # pragma: no cover - surfaced below
                    errors.append(error)
            finally:
                close_old_connections()

        first = threading.Thread(
            target=worker,
            args=("first", "ymath-uat-full-setup-first"),
            name="ymath-first-setup",
        )
        second = threading.Thread(
            target=worker,
            args=("second", "ymath-uat-full-setup-second"),
            name="ymath-second-setup",
        )
        with patch.dict(os.environ, {"YMATH_REALUSE_SCENARIO_PASSWORD": "pg-command-password"}):
            with patch.object(Command, "_lock_tenant_code", new=staticmethod(coordinated_lock)):
                first.start()
                self.assertTrue(first_locked.wait(10))
                second.start()
                self.assertTrue(second_started.wait(10))
                try:
                    self._wait_for_advisory_lock("ymath-uat-full-setup-second")
                finally:
                    allow_first_commit.set()
                first.join(120)
                second.join(120)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes["first"][0], "success")
        self.assertIn("YMATH_REALUSE_SCENARIO_READY", outcomes["first"][1])
        self.assertEqual(outcomes["second"][0], "command_error")
        self.assertIn("--reset", outcomes["second"][1])

        tenant = Tenant.objects.get(code=tenant_code)
        self.assertEqual(tenant.students.count(), 10)
        self.assertEqual(Parent.objects.filter(tenant=tenant).count(), 10)
        self.assertEqual(Staff.objects.filter(tenant=tenant).count(), 10)
        self.assertEqual(
            {
                role: TenantMembership.objects.filter(
                    tenant=tenant,
                    role=role,
                    is_active=True,
                ).count()
                for role in ("student", "parent", "staff", "admin")
            },
            {"student": 10, "parent": 10, "staff": 10, "admin": 1},
        )

    def test_full_setup_then_destroy_waits_on_advisory_lock_and_reads_exact_zero(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL advisory-lock regression")

        tenant_code = "qa-ymath-realuse-concurrent-full-destroy"
        setup_locked = threading.Event()
        destroy_started = threading.Event()
        allow_setup_commit = threading.Event()
        errors: list[BaseException] = []
        outputs = {}
        original_lock = Command._lock_tenant_code

        def coordinated_lock(code):
            original_lock(code)
            if threading.current_thread().name == "ymath-inflight-setup":
                setup_locked.set()
                if not allow_setup_commit.wait(30):
                    raise TimeoutError("in-flight setup command was not released")

        def setup_worker():
            close_old_connections()
            try:
                self._set_application_name("ymath-uat-inflight-setup")
                out = StringIO()
                self._call_full_command(tenant_code=tenant_code, stdout=out)
                outputs["setup"] = out.getvalue()
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)
            finally:
                close_old_connections()

        def destroy_worker():
            close_old_connections()
            try:
                self._set_application_name("ymath-uat-inflight-destroy")
                destroy_started.set()
                out = StringIO()
                self._call_full_command(tenant_code=tenant_code, stdout=out, destroy=True)
                outputs["destroy"] = out.getvalue()
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)
            finally:
                close_old_connections()

        setup = threading.Thread(target=setup_worker, name="ymath-inflight-setup")
        destroy = threading.Thread(target=destroy_worker, name="ymath-inflight-destroy")
        with patch.dict(os.environ, {"YMATH_REALUSE_SCENARIO_PASSWORD": "pg-command-password"}):
            with patch.object(Command, "_lock_tenant_code", new=staticmethod(coordinated_lock)):
                setup.start()
                self.assertTrue(setup_locked.wait(10))
                destroy.start()
                self.assertTrue(destroy_started.wait(10))
                try:
                    self._wait_for_advisory_lock("ymath-uat-inflight-destroy")
                finally:
                    allow_setup_commit.set()
                setup.join(120)
                destroy.join(120)

        self.assertFalse(setup.is_alive())
        self.assertFalse(destroy.is_alive())
        self.assertEqual(errors, [])
        self.assertIn("YMATH_REALUSE_SCENARIO_READY", outputs["setup"])
        cleanup = json.loads(outputs["destroy"].splitlines()[-1])
        self.assertEqual(cleanup["status"], "YMATH_REALUSE_SCENARIO_DESTROYED")
        self.assertEqual(cleanup["remaining"], {"tenants": 0, "users": 0})
        self.assertFalse(Tenant.objects.filter(code__iexact=tenant_code).exists())
        self.assertFalse(get_user_model().objects.filter(tenant__code__iexact=tenant_code).exists())
