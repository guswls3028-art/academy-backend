from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.adapters.db.django.repositories_messaging import (
    claim_notification_slot,
    create_notification_log,
    finalize_notification,
    mark_notification_sending,
    record_pre_provider_rejection,
)
from apps.core.models import Tenant, TenantMembership
from apps.domains.messaging.models import NotificationLog
from apps.domains.messaging.provider_delivery import get_provider_delivery_status
from apps.domains.messaging.security import SENSITIVE_MESSAGE_PLACEHOLDER
from apps.domains.messaging.views.log_views import NotificationLogDetailView, NotificationLogListView


User = get_user_model()


class NotificationLogRedactionTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Redaction", code="redact", is_active=True)
        self.factory = APIRequestFactory()
        self.admin = User.objects.create_user(
            username="redact-owner",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.admin, role="owner")

    def test_replayed_policy_block_preserves_first_receipt_and_never_claims_another_delivery(self):
        source = Tenant.objects.create(name="Guide", code="redact-guide")
        identity = dict(
            tenant_id=self.tenant.pk, source_tenant_id=source.pk, message_mode="alimtalk",
            business_idempotency_key="a" * 64, recipient_fingerprint="b" * 64, origin_type="weekly_class_guide",
            origin_id="guide:42", target_type="parent", target_id="42", sqs_message_id="first",
        )
        outcome = dict(notification_type="weekly_class_guide", message_body="Synthetic guide",
                       failure_reason="common_template_not_allowed")
        with patch("academy.adapters.db.django.repositories_messaging.finalize_notification", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                record_pre_provider_rejection(**identity, **outcome)
        self.assertFalse(NotificationLog.objects.filter(source_tenant=source).exists())
        self.assertTrue(record_pre_provider_rejection(**identity, **outcome))
        self.assertTrue(record_pre_provider_rejection(**dict(identity, sqs_message_id="redelivered"), **outcome))
        log = NotificationLog.objects.get(source_tenant=source)
        for name, value in identity.items():
            self.assertEqual(getattr(log, name), value)
        self.assertEqual((log.status, log.success, log.amount_deducted, log.failure_reason, log.provider_message_id),
                         ("failed", False, 0, outcome["failure_reason"], ""))
        self.assertEqual(claim_notification_slot(**identity), (False, None))

    def test_retiring_proxy_source_keeps_receipt_and_original_scope(self):
        from apps.domains.messaging.credit_services import reserve_notification_credits, rollback_notification_credits
        from apps.domains.messaging.selectors import notification_logs_for_business_tenant

        source = Tenant.objects.create(name="원학원", code="retired-source")
        other = Tenant.objects.create(name="다른 학원", code="active-source")
        direct = NotificationLog.objects.create(tenant=self.tenant, success=True)
        active = NotificationLog.objects.create(tenant=self.tenant, source_tenant=other, success=True)
        proxy = NotificationLog.objects.create(
            tenant=self.tenant, source_tenant=source, success=True,
            message_mode="alimtalk", notification_type="withdrawal_complete",
            business_idempotency_key="original-withdrawal",
        )
        source_id = source.pk
        self.assertTrue(notification_logs_for_business_tenant(source).filter(pk=proxy.pk).exists())
        Tenant.objects.filter(pk=source_id).delete()
        proxy.refresh_from_db()
        self.assertEqual(proxy.retired_source_tenant_id, source_id)
        self.assertIsNone(proxy.source_tenant_id)
        self.assertIsNone(proxy.active_business_tenant_id)
        self.assertEqual(proxy.business_idempotency_key, "original-withdrawal")
        self.assertEqual(list(notification_logs_for_business_tenant(self.tenant)), [direct])
        self.assertEqual(list(notification_logs_for_business_tenant(other)), [active])
        self.assertFalse(notification_logs_for_business_tenant(source_id).exists())
        with self.assertRaisesMessage(ValueError, "notification_billing_tenant_mismatch"):
            reserve_notification_credits(notification_log_id=proxy.pk, billing_tenant_id=self.tenant.pk, amount="1")
        with self.assertRaisesMessage(ValueError, "notification_billing_tenant_mismatch"):
            rollback_notification_credits(notification_log_id=proxy.pk, billing_tenant_id=self.tenant.pk)
        request = self.factory.get(f"/api/v1/messaging/log/{proxy.pk}/")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant
        self.assertEqual(NotificationLogDetailView.as_view()(request, pk=proxy.pk).status_code, 404)

    def test_source_retirement_waits_for_unresolved_proxy_delivery(self):
        from django.db.models.deletion import ProtectedError
        from django.db import transaction

        source = Tenant.objects.create(name="진행 중", code="in-flight-proxy")
        proxy = NotificationLog.objects.create(tenant=self.tenant, source_tenant=source, status="sending")
        with self.assertRaises(ProtectedError), transaction.atomic():
            source.delete()
        proxy.refresh_from_db()
        self.assertEqual(proxy.source_tenant_id, source.pk)
        self.assertIsNone(proxy.retired_source_tenant_id)
        self.assertTrue(Tenant.objects.filter(pk=source.pk).exists())

    def test_sensitive_notification_type_does_not_store_message_body(self):
        created = create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("0"),
            recipient_summary="010****1234",
            template_summary="비밀번호 재설정(학생)",
            message_body="임시 비밀번호: 12345678",
            message_mode="alimtalk",
            provider_message_id="group-create-1",
            provider_reference_kind="group",
            notification_type="password_reset_student",
        )

        self.assertTrue(created)
        log = NotificationLog.objects.get()
        self.assertEqual(log.message_body, SENSITIVE_MESSAGE_PLACEHOLDER)
        self.assertEqual(log.provider_message_id, "group-create-1")
        self.assertEqual(log.provider_reference_kind, "group")

    def test_target_sanitizer_handles_legacy_formatted_phone(self):
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("0"),
            recipient_summary="010****5678",
            target_id="parent:17:+82-10-1234-5678",
        )

        self.assertEqual(NotificationLog.objects.get().target_id, "parent:17")

    def test_finalize_redacts_sensitive_body_on_claimed_log(self):
        claimed, log_id = claim_notification_slot(
            tenant_id=self.tenant.id,
            message_mode="alimtalk",
            business_idempotency_key="redact-finalize",
            sqs_message_id="sqs-redact",
            target_id="parent:7:01012345678",
        )
        self.assertTrue(claimed)
        self.assertTrue(mark_notification_sending(log_id))

        finalize_notification(
            log_id,
            success=True,
            message_body="인증번호: 112233",
            provider_message_id="group-finalize-1",
            provider_reference_kind="group",
            notification_type="password_find_otp",
        )

        log = NotificationLog.objects.get(id=log_id)
        self.assertEqual(log.message_body, SENSITIVE_MESSAGE_PLACEHOLDER)
        self.assertEqual(log.provider_message_id, "group-finalize-1")
        self.assertEqual(log.provider_reference_kind, "group")
        self.assertEqual(log.target_id, "parent:7")

    def test_non_sensitive_body_keeps_body_but_masks_secret_like_lines(self):
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("0"),
            recipient_summary="010****1234",
            template_summary="일반 안내",
            message_body="안내 본문\n비밀번호: 1234\n감사합니다",
            message_mode="alimtalk",
            notification_type="clinic_reservation_created",
        )

        log = NotificationLog.objects.get()
        self.assertIn("안내 본문", log.message_body)
        self.assertIn("비밀번호: [보안상 숨김]", log.message_body)
        self.assertNotIn("1234", log.message_body)

    def test_log_api_exposes_provider_message_id_for_provider_verification(self):
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="010****1234",
            template_summary="실발송 검증",
            message_body="통제번호 실발송 검증",
            message_mode="alimtalk",
            provider_message_id="group-provider-proof",
            notification_type="manual_send",
        )
        log = NotificationLog.objects.get()

        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=self.admin)
        list_request.user = self.admin
        list_request.tenant = self.tenant
        list_response = NotificationLogListView.as_view()(list_request)

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data["results"][0]["provider_message_id"], "group-provider-proof")
        self.assertTrue(list_response.data["results"][0]["provider_evidence"])
        self.assertNotEqual(
            list_response.data["results"][0]["provider_message_reference"],
            "group-provider-proof",
        )
        self.assertFalse(list_response.data["results"][0]["message_body_included"])
        self.assertEqual(list_response.data["results"][0]["message_body"], "")

        detail_request = self.factory.get(f"/api/v1/messaging/log/{log.id}/")
        force_authenticate(detail_request, user=self.admin)
        detail_request.user = self.admin
        detail_request.tenant = self.tenant
        detail_response = NotificationLogDetailView.as_view()(detail_request, pk=log.id)

        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["provider_message_id"], "group-provider-proof")
        self.assertEqual(detail_response.data["body_visibility"], "available")
        self.assertEqual(detail_response.data["message_body"], "통제번호 실발송 검증")

    def test_log_api_restricts_body_and_exact_provider_id_for_teacher(self):
        teacher = User.objects.create_user(
            username="redact-teacher",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=teacher, role="teacher")
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="최정원 0109****",
            template_summary="클리닉 예약 안내",
            message_body="최정원 학생의 클리닉은 8월 24일입니다.",
            message_mode="alimtalk",
            provider_message_id="group-private-provider-proof",
            notification_type="clinic_reservation_created",
        )
        log = NotificationLog.objects.get()

        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=teacher)
        list_request.user = teacher
        list_request.tenant = self.tenant
        list_response = NotificationLogListView.as_view()(list_request)

        self.assertEqual(list_response.status_code, 200)
        list_item = list_response.data["results"][0]
        self.assertEqual(list_item["message_body"], "")
        self.assertFalse(list_item["message_body_included"])
        self.assertEqual(list_item["body_visibility"], "restricted")
        self.assertEqual(list_item["provider_message_id"], "")
        self.assertTrue(list_item["provider_evidence"])
        self.assertNotIn("group-private-provider-proof", str(list_item))

        detail_request = self.factory.get(f"/api/v1/messaging/log/{log.id}/")
        force_authenticate(detail_request, user=teacher)
        detail_request.user = teacher
        detail_request.tenant = self.tenant
        detail_response = NotificationLogDetailView.as_view()(detail_request, pk=log.id)

        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["body_visibility"], "restricted")
        self.assertEqual(detail_response.data["message_body"], "")
        self.assertEqual(detail_response.data["provider_message_id"], "")
        self.assertTrue(detail_response.data["provider_evidence"])
        self.assertNotIn("group-private-provider-proof", str(detail_response.data))

    def test_log_api_explains_sensitive_body_without_restoring_it(self):
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("0"),
            recipient_summary="010****1234",
            template_summary="가입 안내(학생)",
            message_body="아이디: student / 임시 비밀번호: secret",
            message_mode="alimtalk",
            provider_message_id="group-sensitive-proof",
            notification_type="registration_approved_student",
        )
        log = NotificationLog.objects.get()
        detail_request = self.factory.get(f"/api/v1/messaging/log/{log.id}/")
        force_authenticate(detail_request, user=self.admin)
        detail_request.user = self.admin
        detail_request.tenant = self.tenant

        detail_response = NotificationLogDetailView.as_view()(detail_request, pk=log.id)

        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["body_visibility"], "sensitive_redacted")
        self.assertEqual(detail_response.data["message_body"], SENSITIVE_MESSAGE_PLACEHOLDER)
        self.assertNotIn("아이디: student", detail_response.data["message_body"])
        self.assertNotIn("secret", detail_response.data["message_body"])

    def test_log_api_projects_provider_failure_to_safe_user_summary(self):
        NotificationLog.objects.create(
            tenant=self.tenant,
            success=False,
            status="failed",
            message_mode="alimtalk",
            failure_reason="provider rejected 01012345678 from 203.0.113.10",
        )
        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=self.admin)
        list_request.user = self.admin
        list_request.tenant = self.tenant

        list_response = NotificationLogListView.as_view()(list_request)

        item = list_response.data["results"][0]
        self.assertEqual(item["failure_code"], "failed")
        self.assertEqual(
            item["failure_reason"],
            "알림톡 발송을 완료하지 못했습니다. 관리자에게 문의해 주세요.",
        )
        self.assertNotIn("01012345678", str(item))
        self.assertNotIn("203.0.113.10", str(item))

    def test_ambiguous_log_keeps_unconfirmed_semantics_for_unrecognized_provider_error(self):
        NotificationLog.objects.create(
            tenant=self.tenant,
            success=False,
            status="ambiguous",
            message_mode="alimtalk",
            failure_reason="The read operation timed out",
        )
        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=self.admin)
        list_request.user = self.admin
        list_request.tenant = self.tenant

        list_response = NotificationLogListView.as_view()(list_request)

        item = list_response.data["results"][0]
        self.assertEqual(item["failure_code"], "provider_unconfirmed")
        self.assertEqual(
            item["failure_reason"],
            "공급사 접수 결과를 자동 확인하지 못했습니다. 관리자 확인이 필요합니다.",
        )
        self.assertNotIn("timed out", str(item))

    def test_log_api_keeps_active_attention_and_failed_filters_distinct(self):
        for log_status, success in (
            ("processing", False),
            ("sending", False),
            ("retryable_failed", False),
            ("ambiguous", False),
            ("failed", False),
            ("sent", True),
        ):
            NotificationLog.objects.create(
                tenant=self.tenant,
                success=success,
                status=log_status,
                message_mode="alimtalk",
            )

        expected_statuses = {
            "active": {"processing", "sending", "retryable_failed"},
            "attention": {"ambiguous"},
            "failure": {"failed"},
        }
        for status_filter, expected in expected_statuses.items():
            with self.subTest(status_filter=status_filter):
                request = self.factory.get(
                    "/api/v1/messaging/log/",
                    {"status": status_filter, "page_size": 50},
                )
                force_authenticate(request, user=self.admin)
                request.user = self.admin
                request.tenant = self.tenant

                response = NotificationLogListView.as_view()(request)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    {item["status"] for item in response.data["results"]},
                    expected,
                )

    def test_log_api_excludes_non_alimtalk_legacy_records(self):
        legacy = NotificationLog.objects.create(
            tenant=self.tenant,
            success=True,
            status="sent",
            message_mode="sms",
            message_body="legacy text",
        )
        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=self.admin)
        list_request.user = self.admin
        list_request.tenant = self.tenant

        list_response = NotificationLogListView.as_view()(list_request)

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data["count"], 0)

        detail_request = self.factory.get(f"/api/v1/messaging/log/{legacy.id}/")
        force_authenticate(detail_request, user=self.admin)
        detail_request.user = self.admin
        detail_request.tenant = self.tenant

        detail_response = NotificationLogDetailView.as_view()(
            detail_request,
            pk=legacy.id,
        )

        self.assertEqual(detail_response.status_code, 404)

    def test_log_api_includes_owner_proxy_logs_for_source_tenant(self):
        owner = Tenant.objects.create(name="Owner Sender", code="owner-sender", is_active=True)
        create_notification_log(
            tenant_id=owner.id,
            source_tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="010****7466",
            template_summary="가입 안내(학부모)",
            message_body="학부모 가입 안내",
            message_mode="alimtalk",
            provider_message_id="group-source-tenant-proof",
            notification_type="registration_approved_parent",
            target_type="account",
            target_id="parent:123:01031217466",
            target_name="E2E 학생",
        )
        log = NotificationLog.objects.get(provider_message_id="group-source-tenant-proof")
        self.assertEqual(log.target_id, "parent:123")
        self.assertNotIn("01031217466", log.target_id)
        NotificationLog.objects.filter(pk=log.pk).update(target_id="parent:123:01031217466")

        list_request = self.factory.get("/api/v1/messaging/log/")
        force_authenticate(list_request, user=self.admin)
        list_request.user = self.admin
        list_request.tenant = self.tenant
        list_response = NotificationLogListView.as_view()(list_request)

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data["results"][0]["id"], log.id)
        self.assertEqual(list_response.data["results"][0]["notification_type"], "registration_approved_parent")
        self.assertEqual(list_response.data["results"][0]["source_tenant_id"], self.tenant.id)
        self.assertEqual(list_response.data["results"][0]["target_id"], "parent:123")
        self.assertNotIn("01031217466", str(list_response.data["results"][0]))

        detail_request = self.factory.get(f"/api/v1/messaging/log/{log.id}/")
        force_authenticate(detail_request, user=self.admin)
        detail_request.user = self.admin
        detail_request.tenant = self.tenant
        detail_response = NotificationLogDetailView.as_view()(detail_request, pk=log.id)

        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["notification_type"], "registration_approved_parent")
        self.assertEqual(detail_response.data["provider_message_id"], "group-source-tenant-proof")
        self.assertEqual(detail_response.data["target_id"], "parent:123")
        self.assertNotIn("01031217466", str(detail_response.data))

    def test_log_api_scopes_owner_proxy_logs_to_business_tenant(self):
        provider_owner = Tenant.objects.create(name="Provider Owner", code="provider-owner", is_active=True)
        other_customer = Tenant.objects.create(name="Other Customer", code="other-customer", is_active=True)
        owner_staff = User.objects.create_user(
            username="provider-owner-staff",
            password="test1234",
            tenant=provider_owner,
            is_staff=True,
        )
        other_staff = User.objects.create_user(
            username="other-customer-staff",
            password="test1234",
            tenant=other_customer,
            is_staff=True,
        )
        TenantMembership.ensure_active(tenant=provider_owner, user=owner_staff, role="staff")
        TenantMembership.ensure_active(tenant=other_customer, user=other_staff, role="staff")

        create_notification_log(
            tenant_id=provider_owner.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="owner native",
            provider_message_id="owner-native",
        )
        create_notification_log(
            tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="customer native",
            provider_message_id="customer-native",
        )
        create_notification_log(
            tenant_id=provider_owner.id,
            source_tenant_id=self.tenant.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="customer proxied",
            provider_message_id="customer-proxied",
        )
        create_notification_log(
            tenant_id=provider_owner.id,
            source_tenant_id=other_customer.id,
            success=True,
            amount_deducted=Decimal("1"),
            recipient_summary="other proxied",
            provider_message_id="other-proxied",
        )
        customer_proxy_log = NotificationLog.objects.get(provider_message_id="customer-proxied")

        def list_for(user, tenant):
            request = self.factory.get("/api/v1/messaging/log/")
            force_authenticate(request, user=user)
            request.user = user
            request.tenant = tenant
            return NotificationLogListView.as_view()(request)

        owner_response = list_for(owner_staff, provider_owner)
        self.assertEqual(owner_response.status_code, 200)
        self.assertEqual(len(owner_response.data["results"]), 1)
        owner_item = owner_response.data["results"][0]
        self.assertEqual(owner_item["recipient_summary"], "owner native")
        self.assertEqual(owner_item["provider_message_id"], "")
        self.assertTrue(owner_item["provider_evidence"])
        self.assertNotEqual(owner_item["provider_message_reference"], "owner-native")
        self.assertNotIn("owner-native", str(owner_item))

        customer_response = list_for(self.admin, self.tenant)
        self.assertEqual(customer_response.status_code, 200)
        self.assertEqual(
            {item["provider_message_id"] for item in customer_response.data["results"]},
            {"customer-native", "customer-proxied"},
        )

        owner_detail_request = self.factory.get(f"/api/v1/messaging/log/{customer_proxy_log.id}/")
        force_authenticate(owner_detail_request, user=owner_staff)
        owner_detail_request.user = owner_staff
        owner_detail_request.tenant = provider_owner
        owner_detail = NotificationLogDetailView.as_view()(owner_detail_request, pk=customer_proxy_log.id)
        self.assertEqual(owner_detail.status_code, 404)

        other_detail_request = self.factory.get(f"/api/v1/messaging/log/{customer_proxy_log.id}/")
        force_authenticate(other_detail_request, user=other_staff)
        other_detail_request.user = other_staff
        other_detail_request.tenant = other_customer
        other_detail = NotificationLogDetailView.as_view()(other_detail_request, pk=customer_proxy_log.id)
        self.assertEqual(other_detail.status_code, 404)

        customer_detail_request = self.factory.get(f"/api/v1/messaging/log/{customer_proxy_log.id}/")
        force_authenticate(customer_detail_request, user=self.admin)
        customer_detail_request.user = self.admin
        customer_detail_request.tenant = self.tenant
        customer_detail = NotificationLogDetailView.as_view()(
            customer_detail_request,
            pk=customer_proxy_log.id,
        )
        self.assertEqual(customer_detail.status_code, 200)

    def test_clinic_scope_returns_only_clinic_alimtalk_rows(self):
        clinic_log = NotificationLog.objects.create(
            tenant=self.tenant,
            success=True,
            status="sent",
            message_mode="alimtalk",
            notification_type="clinic_reminder",
            provider_message_id="group-clinic-accepted",
            target_name="클리닉 학생",
        )
        NotificationLog.objects.create(
            tenant=self.tenant,
            success=True,
            status="sent",
            message_mode="alimtalk",
            notification_type="exam_score_published",
            target_name="시험 학생",
        )

        request = self.factory.get("/api/v1/messaging/log/?scope=clinic")
        force_authenticate(request, user=self.admin)
        request.user = self.admin
        request.tenant = self.tenant

        response = NotificationLogListView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], clinic_log.id)
        self.assertEqual(
            response.data["results"][0]["provider_delivery_status"],
            "provider_accepted",
        )

    @patch("apps.domains.messaging.views.log_views.get_provider_delivery_status")
    def test_detail_verifies_final_provider_delivery_without_exposing_provider_payload(
        self,
        get_provider_delivery_status,
    ):
        log = NotificationLog.objects.create(
            tenant=self.tenant,
            success=True,
            status="sent",
            message_mode="alimtalk",
            notification_type="clinic_check_in",
            provider_message_id="group-clinic-delivered",
            target_name="클리닉 학생",
        )
        checked_at = timezone.now()
        get_provider_delivery_status.return_value = {
            "status": "delivered",
            "status_code": "4000",
            "checked_at": checked_at,
            "updated_at": checked_at,
            "failure_reason": "",
        }
        request = self.factory.get(
            f"/api/v1/messaging/log/{log.id}/?verify_provider=true"
        )
        force_authenticate(request, user=self.admin)
        request.user = self.admin
        request.tenant = self.tenant

        response = NotificationLogDetailView.as_view()(request, pk=log.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["provider_delivery_status"], "delivered")
        self.assertEqual(response.data["provider_status_code"], "4000")
        self.assertEqual(response.data["provider_delivery_checked_at"], checked_at)
        self.assertNotIn("group-clinic-delivered", response.data["provider_delivery_failure_reason"])
        get_provider_delivery_status.assert_called_once_with(log)

    @patch("apps.domains.messaging.provider_delivery.get_solapi_client")
    def test_provider_delivery_status_distinguishes_acceptance_delivery_and_failure(
        self,
        get_solapi_client,
    ):
        log = NotificationLog.objects.create(
            tenant=self.tenant,
            success=True,
            status="sent",
            message_mode="alimtalk",
            provider_message_id="group-clinic-status",
        )
        message = SimpleNamespace(
            status="SENDING",
            status_code="2000",
            date_updated=timezone.now(),
            date_reported=None,
        )
        get_solapi_client.return_value.get_messages.return_value = SimpleNamespace(
            message_list={"private-message-id": message},
        )

        accepted = get_provider_delivery_status(log)
        self.assertEqual(accepted["status"], "provider_accepted")
        self.assertEqual(accepted["status_code"], "2000")

        message.status = "COMPLETE"
        message.status_code = "4000"
        delivered = get_provider_delivery_status(log)
        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(delivered["status_code"], "4000")

        sdk_shaped_message = SimpleNamespace(
            status_code="4000",
            date_updated=timezone.now(),
        )
        get_solapi_client.return_value.get_messages.return_value = SimpleNamespace(
            message_list={"private-sdk-message-id": sdk_shaped_message},
        )
        sdk_shaped_delivery = get_provider_delivery_status(log)
        self.assertEqual(sdk_shaped_delivery["status"], "delivered")

        sdk_shaped_message.status_code = "3000"
        carrier_pending = get_provider_delivery_status(log)
        self.assertEqual(carrier_pending["status"], "provider_accepted")

        pending_message = SimpleNamespace(
            status="SENDING",
            status_code="2000",
            date_updated=timezone.now(),
            date_reported=None,
        )
        get_solapi_client.return_value.get_messages.return_value = SimpleNamespace(
            message_list={
                "private-message-id": message,
                "private-pending-id": pending_message,
            },
        )
        partial = get_provider_delivery_status(log)
        self.assertEqual(partial["status"], "provider_accepted")

        get_solapi_client.return_value.get_messages.return_value = SimpleNamespace(
            message_list={"private-message-id": message},
        )
        message.status_code = "4001"
        failed = get_provider_delivery_status(log)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["status_code"], "4001")
        self.assertNotIn("private-message-id", str(failed))
        message.status = "FAILED"
        message.status_code = "3058"
        no_route = get_provider_delivery_status(log)
        self.assertEqual(no_route["status"], "failed")
        self.assertIn("전송경로 없음(3058)", no_route["failure_reason"])
        self.assertIn("단정할 수 없습니다", no_route["failure_reason"])
        self.assertNotIn("private-message-id", str(no_route))
