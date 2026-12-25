"""Authenticated family reads and owner-only invoice guide writes."""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.models import TenantMembership
from apps.domains.fees import guides, services
from apps.domains.fees.models import FeePayment, FeeTemplate, InvoiceItem, StudentFee, StudentInvoice
from apps.domains.fees.tests.test_payment_lifecycle import FeesTestMixin, Lecture


class InvoiceGuideTests(FeesTestMixin, APITestCase):
    deposit = "/api/v1/fees/deposit-account/"
    invoices = "/api/v1/fees/invoices/"
    student_invoices = "/api/v1/student/fees/invoices/"
    reminders = invoices + "reminders/"

    def setUp(self):
        self.tenant = self.make_tenant("guide_test")
        self.other = self.make_tenant("guide_other")
        self.staff = get_user_model().objects.create_user(username="fees_owner", name="합성 담당자", tenant=self.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="owner")
        self.student = self.make_student(self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.student.user, role="student")
        self.invoice = self.make_invoice(self.tenant, self.student)
        self.headers = {"HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": self.tenant.code}
        self.client.force_authenticate(self.staff)

    def get(self, path):
        response = self.client.get(path, **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def post(self, path, body, status=200):
        response = self.client.post(path, body, format="json", **self.headers)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def selection(self, *invoices):
        return {
            "request_id": str(uuid.uuid4()),
            "items": [{"id": inv.id, "expected_version": guides.invoice_version(inv)} for inv in invoices],
        }

    def test_account_version_scope_reset_and_permission(self):
        current = self.get(self.deposit)
        self.assertEqual(current["number"], "")
        account = dict(bank="합성은행", number="000-123-456", holder="테스트", expected_version=current["version"])
        def put(data):
            return self.client.put(self.deposit, data, format="json", **self.headers)
        self.assertEqual(put(dict(account, number="123")).status_code, 400)
        self.assertEqual(put(dict(account, holder="")).status_code, 400)
        self.assertEqual(put(account).status_code, 200)
        self.assertEqual(put(account).status_code, 409)
        self.assertEqual(self.get(self.deposit)["number"], account["number"])
        self.assertFalse(guides.FeeDepositAccount.objects.filter(tenant=self.other).exists())
        self.client.force_authenticate(self.student.user)
        self.assertEqual(self.client.get(self.deposit, **self.headers).status_code, 403)
        self.assertEqual(put(account).status_code, 403)
        self.post(self.reminders, self.selection(self.invoice), 403)
        path = f"{self.student_invoices}{self.invoice.pk}/"
        self.assertEqual(self.get(path)["deposit_account"]["number"], account["number"])
        self.client.force_authenticate(self.staff)
        clear = dict(bank="", number="", holder="", expected_version=self.get(self.deposit)["version"])
        self.assertEqual(put(clear).status_code, 200)
        self.client.force_authenticate(self.student.user)
        self.assertIsNone(self.get(path)["deposit_account"])

    def test_generated_textbook_snapshot_and_legacy_evidence(self):
        template = FeeTemplate.objects.create(
            tenant=self.tenant, name="교재 1", fee_type="TEXTBOOK", amount=10_000,
        )
        StudentFee.objects.create(tenant=self.tenant, student=self.student, fee_template=template)
        result = services.generate_monthly_invoices(self.tenant, 2026, 5, timezone.localdate())
        self.assertEqual(result["created"], 1)
        issued = StudentInvoice.objects.get(tenant=self.tenant, billing_month=5)
        row = self.invoice.items.get()
        row.fee_template = template
        row.description = template.name
        # Source is newer than this older item, so its type is not evidence.
        row.save()
        InvoiceItem.objects.filter(pk=row.pk).update(created_at=template.updated_at - timedelta(seconds=2))
        self.assertFalse(self.get(f"{self.invoices}{self.invoice.pk}/")["has_textbooks"])
        legacy = InvoiceItem.objects.create(
            tenant=self.tenant, invoice=self.invoice, fee_template=template, description=template.name, amount=0,
        )
        InvoiceItem.objects.filter(pk=legacy.pk).update(created_at=template.updated_at)
        self.assertFalse(self.get(f"{self.invoices}{self.invoice.pk}/")["has_textbooks"])
        InvoiceItem.objects.filter(pk=legacy.pk).update(created_at=template.updated_at + timedelta(seconds=2))
        self.assertTrue(self.get(f"{self.invoices}{self.invoice.pk}/")["has_textbooks"])
        template.fee_type = "OTHER"
        template.save()
        self.assertFalse(self.get(f"{self.invoices}{self.invoice.pk}/")["has_textbooks"])
        self.assertEqual(self.get(self.invoices + "?fee_type=TEXTBOOK")["results"][0]["id"], issued.id)
        legacy.delete()
        self.assertTrue(self.get(f"{self.invoices}{issued.pk}/")["has_textbooks"])

    def test_filters_and_dashboard_keep_issued_types_after_template_edits(self):
        book = FeeTemplate.objects.create(
            tenant=self.tenant, name="교재", fee_type="TEXTBOOK", amount=10_000,
        )
        tuition = self.make_fee_template(self.tenant)
        for template in (book, tuition):
            StudentFee.objects.create(tenant=self.tenant, student=self.student, fee_template=template)
        result = services.generate_monthly_invoices(self.tenant, 2026, 5, timezone.localdate())
        self.assertEqual(result, {"created": 1, "skipped": 0, "errors": []})
        issued = StudentInvoice.objects.get(tenant=self.tenant, billing_month=5)
        for template, new_type in ((book, "OTHER"), (tuition, "TEXTBOOK")):
            response = self.client.patch(
                f"/api/v1/fees/templates/{template.pk}/", {"fee_type": new_type},
                format="json", **self.headers,
            )
            self.assertEqual(response.status_code, 200, response.data)

        path = self.invoices + "?billing_year=2026&billing_month=5&fee_type="
        for fee_type, ids in (("TUITION", [issued.pk]), ("TEXTBOOK", [issued.pk]), ("OTHER", [])):
            with self.subTest(fee_type=fee_type):
                self.assertEqual([r["id"] for r in self.get(path + fee_type)["results"]], ids)
        self.assertEqual(self.get("/api/v1/fees/dashboard/?year=2026&month=5")["by_fee_type"], [
            {"fee_type": "TUITION", "total": 100_000},
            {"fee_type": "TEXTBOOK", "total": 10_000},
        ])
        self.client.force_authenticate(self.student.user)
        lines = self.get(f"{self.student_invoices}{issued.pk}/")["items"]
        self.assertEqual([line["amount"] for line in lines if line["is_textbook"]], [10_000])

    def test_legacy_classification_groups_unknowns_once_and_scopes_related_rows(self):
        book = FeeTemplate.objects.create(
            tenant=self.tenant, name="새 교재", fee_type="TEXTBOOK", amount=100,
        )
        self.invoice.items.update(fee_template=book)
        other = self.make_invoice(self.tenant, self.make_student(self.tenant, 2), total=1_000)
        other.items.update(issued_fee_type="OTHER")
        foreign = self.make_invoice(self.other, self.make_student(self.other), total=9_000)
        InvoiceItem.objects.create(
            tenant=self.tenant, invoice=foreign, description="잘못 연결된 항목",
            issued_fee_type="OTHER", amount=9_000,
        )
        with self.assertNumQueries(2):
            stats = services.get_dashboard_stats(self.tenant, 2026, 4)
        self.assertEqual(stats["by_fee_type"], [{"fee_type": "OTHER", "total": 101_000}])
        self.assertEqual(self.get(self.invoices + "?fee_type=TEXTBOOK")["count"], 0)
        self.assertEqual(self.get(self.invoices + "?fee_type=OTHER")["count"], 2)

    def test_equal_lines_count_once_each_without_duplicating_filtered_invoice(self):
        lecture = Lecture.objects.create(tenant=self.tenant, title="반", name="반", subject="MATH")
        template = self.make_fee_template(self.tenant, amount=50_000)
        template.lecture = lecture
        template.save()
        self.invoice.items.update(fee_template=template, amount=50_000)
        InvoiceItem.objects.create(
            tenant=self.tenant, invoice=self.invoice, fee_template=template,
            description=template.name, amount=50_000, issued_fee_type="TUITION",
        )
        filtered = self.get(self.invoices + f"?lecture={lecture.pk}&fee_type=TUITION")
        self.assertEqual([row["id"] for row in filtered["results"]], [self.invoice.pk])
        self.assertEqual(services.get_dashboard_stats(self.tenant, 2026, 4)["by_fee_type"], [
            {"fee_type": "TUITION", "total": 100_000},
        ])

    def test_public_note_and_proof_exclude_staff_data_and_cross_links(self):
        invoice = self.invoice
        line = invoice.items.get()
        line.issued_fee_type = "TEXTBOOK"
        line.save()
        pay = services.record_payment(
            self.tenant, invoice.pk, 15_000, "CASH", memo="private", receipt_note="private", recorded_by=self.staff,
        )
        detail = self.get(f"{self.invoices}{invoice.pk}/")
        payload = {
            "expected_version": detail["version"], "memo": "private",
            "items": [{"id": line.pk, "textbook_note": "수업 전에 수령"}],
            "payments": [{"id": pay.pk, "public_receipt": "영수증 A-1"}],
        }
        path = f"{self.invoices}{invoice.pk}/guide/"
        self.post(path, dict(payload, items=[]), 409)
        self.post(path, dict(payload, payments=[]), 409)
        self.post(path, payload)
        self.post(path, payload, 409)
        other_student = self.make_student(self.tenant, suffix=2)
        foreign_invoice = self.make_invoice(self.other, self.make_student(self.other))
        InvoiceItem.objects.create(tenant=self.other, invoice=invoice, amount=10, description="private")
        malformed = FeePayment.objects.create(
            tenant=self.tenant, invoice=foreign_invoice, student=self.student,
            payment_method="CASH", amount=5, paid_at=timezone.now(), public_receipt="private",
        )
        FeePayment.objects.create(
            tenant=self.tenant, invoice=invoice, student=other_student,
            payment_method="CASH", amount=5, paid_at=timezone.now(), public_receipt="private",
        )
        self.post(f"/api/v1/fees/payments/{malformed.id}/cancel/", {}, 404)
        self.client.force_authenticate(self.student.user)
        self.post(path, payload, 403)
        family = self.get(f"{self.student_invoices}{invoice.pk}/")
        self.assertEqual(len(family["items"]), 1)
        self.assertEqual(family["items"][0]["textbook_note"], "수업 전에 수령")
        self.assertEqual(family["payments"][0]["public_receipt"], "영수증 A-1")
        self.assertEqual(family["payments"], self.get("/api/v1/student/fees/payments/"))
        self.assertEqual(len(family["payments"]), 1)
        for data in (family, self.get(self.student_invoices)):
            for private in ("private", "phone", "student_name", "recorded_by", "created_by", "receipt_note", "memo"):
                self.assertNotIn(private, str(data))

    @patch("apps.domains.fees.services._send_payment_complete_notification")
    def test_exact_selection_idempotency_partial_payment_and_reversal(self, send):
        invoice = self.invoice
        second = self.make_invoice(self.tenant, self.make_student(self.tenant, suffix=2))
        foreign = self.make_invoice(self.other, self.make_student(self.other))
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.reminders, self.selection(), 400)
            self.post(self.reminders, self.selection(invoice, invoice), 400)
            self.post(self.reminders, self.selection(invoice, foreign), 404)
            selected = self.selection(invoice)
            selected["requested_by_id"] = self.student.user.pk
            selected["requested_by_name"] = "위조"
            stale = self.selection(invoice, second)
            self.assertFalse(self.post(self.reminders, selected)["replayed"])
            self.assertTrue(self.post(self.reminders, selected)["replayed"])
            self.post(self.reminders, stale, 409)
            second.refresh_from_db()
            self.assertIsNone(second.reminder_history)
            detail = self.get(f"{self.invoices}{invoice.pk}/")
            self.assertEqual(detail["reminder_count"], 1)
            event = detail["reminder_history"][0]
            self.assertEqual(set(event), {"at", "amount", "requested_by_id", "requested_by_name"})
            self.assertEqual(event["requested_by_id"], self.staff.pk)
            self.assertEqual(event["requested_by_name"], "합성 담당자")
            self.client.force_authenticate(self.student.user)
            self.assertTrue(self.get(self.student_invoices)[0]["active_reminder_at"])
            for data in [self.get(self.student_invoices), self.get(f"{self.student_invoices}{invoice.pk}/")]:
                self.assertNotIn("requested_by", str(data))
                self.assertNotIn("합성 담당자", str(data))
                self.assertNotIn("reminder_history", str(data))
            self.client.force_authenticate(self.staff)
        send.assert_not_called()
        invoice.refresh_from_db()
        previous = self.selection(invoice)
        pay = services.record_payment(self.tenant, invoice.pk, 15_000, "CASH")
        self.post(self.reminders, previous, 409)
        invoice.refresh_from_db()
        self.assertIsNone(guides.active_reminder(invoice))
        self.post(self.reminders, self.selection(invoice))
        services.cancel_payment(self.tenant, pay.pk)
        invoice.refresh_from_db()
        self.assertIsNone(guides.active_reminder(invoice))
        self.assertEqual(len(invoice.reminder_history), 2)
        services.record_payment(self.tenant, invoice.pk, invoice.total_amount, "CASH")
        invoice.refresh_from_db()
        self.post(self.reminders, self.selection(invoice), 409)
        self.assertTrue(self.post(self.reminders, selected)["replayed"])
        self.client.force_authenticate(self.student.user)
        self.assertIsNone(self.get(f"{self.student_invoices}{invoice.pk}/")["active_reminder_at"])

    def test_requester_is_an_immutable_admin_only_snapshot_and_legacy_is_unknown(self):
        self.post(self.reminders, self.selection(self.invoice))
        path = f"{self.invoices}{self.invoice.pk}/"
        self.staff.name = "변경 후"
        self.staff.save(update_fields=["name"])
        self.assertEqual(self.get(path)["reminder_history"][0]["requested_by_name"], "합성 담당자")
        self.invoice.refresh_from_db()
        event = self.invoice.reminder_history[0]
        del event["requested_by_id"], event["requested_by_name"]
        self.invoice.save(update_fields=["reminder_history"])
        old = self.get(path)["reminder_history"][0]
        self.assertIsNone(old["requested_by_id"])
        self.assertIsNone(old["requested_by_name"])
        teacher = get_user_model().objects.create_user(username="ordinary_teacher", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=teacher, role="teacher")
        self.client.force_authenticate(teacher)
        self.assertEqual(self.client.get(path, **self.headers).status_code, 403)
        self.post(self.reminders, self.selection(self.invoice), 403)
