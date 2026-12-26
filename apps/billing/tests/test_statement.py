from datetime import datetime, timedelta, timezone as utc_timezone
from unittest.mock import patch

from django.utils import timezone

from apps.billing.models import BankTransferNotice, PaymentTransaction
from apps.billing.services import bank_transfer_service, statement
from apps.billing.statement_views import StatementInvoiceSerializer
from apps.billing.tests.test_payment_notices import BillingReadTestCase
from apps.core.models import TenantMembership


class BillingStatementTests(BillingReadTestCase):
    notices = "/api/v1/billing/overdue-notices/"
    ledger = "/api/v1/billing/statement/"

    def setUp(self):
        super().setUp()
        self.owner = self.member(self.school, "owner")

    def read(self, url, **params):
        response = self.get(url, self.owner, self.school, **params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def notice(self, invoice, status="SUBMITTED"):
        return BankTransferNotice.objects.create(
            invoice=invoice, amount=invoice.total_amount, depositor_name="Private",
            submitted_at=timezone.now(), deposited_at=timezone.now(),
            status=status, reviewed_at=None if status == "SUBMITTED" else timezone.now(),
            rejection_reason="Private" if status == "REJECTED" else "",
        )

    def tx(self, invoice, status, refunded=0, **kwargs):
        return PaymentTransaction.objects.create(
            tenant=invoice.tenant, invoice=invoice, amount=invoice.total_amount, status=status,
            processed_at=timezone.now(), refunded_amount=refunded,
            refunded_at=timezone.now() if refunded else None, provider_payment_key="Private",
            response_payload={"private": "Private"}, **kwargs,
        )

    def test_scope_roles_exclusions_and_read_only(self):
        for tenant in (self.school, self.other, self.platform, self.exempt):
            self.invoice(tenant, -1)
        for role in ("admin", "teacher", "staff", "parent", "student"):
            user = self.staff if role == "staff" else self.member(self.school, role)
            self.assertEqual(self.get(self.ledger, user, self.school).status_code, 403)
            response = self.get(self.notices, user, self.school, tenant=self.other.code)
            if role in ("parent", "student"):
                self.assertEqual(response.status_code, 403)
            else:
                self.assertEqual(response.data["count"], 1)
                self.assertEqual(response.data["results"][0]["tenant_name"], self.school.name)
        for tenant in (self.platform, self.exempt):
            owner = self.operator if tenant == self.platform else self.member(tenant, "owner")
            self.assertEqual(self.get(self.notices, owner, tenant).data["count"], 0)
            self.assertEqual(self.get(self.ledger, owner, tenant).data["summary"]["overdue_count"], 0)
        for url in (self.ledger, self.notices):
            self.assertIn(self.get(url, None, self.school).status_code, (401, 403))
            self.assertEqual(self.get(url, self.owner, self.other).status_code, 403)
            self.assertEqual(self.get(url, self.owner, self.school).data["count"], 1)
            self.assertEqual(self.client.post(
                url, {}, HTTP_HOST="localhost", HTTP_X_TENANT_CODE=self.school.code,
            ).status_code, 405)
        TenantMembership.objects.filter(user=self.owner).update(is_active=False)
        for url in (self.ledger, self.notices):
            self.assertEqual(self.get(url, self.owner, self.school).status_code, 403)

    def test_korea_midnight_and_overdue_filter_match_even_for_failed_cards(self):
        midnight = datetime(2026, 12, 25, 15, tzinfo=utc_timezone.utc)
        self.today = timezone.localdate(midnight)
        self.invoice(self.school, status="OVERDUE")
        self.invoice(self.school, 1, status="SCHEDULED")
        rejected = self.invoice(self.school, -1)
        self.notice(rejected, "REJECTED")
        self.invoice(self.school, -2, billing_mode="AUTO_CARD", status="FAILED")
        self.invoice(self.school, -3, due_date=self.today - timedelta(days=1))
        with timezone.override("UTC"), patch("django.utils.timezone.now", return_value=midnight):
            first = self.read(self.notices, page_size=2)
            self.assertEqual(first["count"], 3)
            self.assertTrue(first["next"])
            rows = first["results"] + self.read(self.notices, page_size=2, page=2)["results"]
            self.assertEqual([(row["state"], row["days_overdue"]) for row in rows],
                             [("FAILED", 60), ("REJECTED", 30), ("UNPAID", 1)])
            self.assertEqual(set(rows[0]), {
                "tenant_name", "period_start", "period_end", "due_date",
                "total_amount", "state", "days_overdue",
            })
            statement_rows = self.read(self.ledger, status="overdue")
            self.assertEqual(statement_rows["count"], 3)
            self.assertEqual(statement_rows["summary"]["overdue_amount"], 198000 * 3)
            self.assertCountEqual(
                [row["period_start"] for row in rows],
                [row["period_start"] for row in statement_rows["results"]],
            )
            self.assertEqual(self.read(self.ledger, status="open")["count"], 4)
        with patch("django.utils.timezone.now", return_value=midnight - timedelta(seconds=1)):
            self.assertEqual(self.read(self.notices)["count"], 2)

    def test_ineligible_payment_evidence_and_review_outcome(self):
        for index, status in enumerate(("PENDING", "PROCESSING", "SUCCESS", "REFUNDED", "PARTIALLY_REFUNDED"), 1):
            self.tx(self.invoice(self.school, -index), status)
        self.invoice(self.school, -6, status="PAID")
        self.invoice(self.school, -7, paid_at=timezone.now())
        self.invoice(self.school, -8, status="VOID")
        self.invoice(self.school, -9, total_amount=0)
        self.notice(self.invoice(self.school, -10), "CONFIRMED")
        bill = self.invoice(self.school, -11)
        submitted = self.notice(bill)
        self.assertEqual(self.read(self.notices)["count"], 0)
        review = self.read(self.ledger, status="review")
        self.assertEqual(review["summary"]["review_count"], 1)
        self.assertEqual(review["summary"]["review_amount"], bill.total_amount)
        self.assertEqual(review["results"][0]["days_overdue"], 0)
        self.assertEqual(review["results"][0]["notice_status"], "SUBMITTED")
        self.assertIsNotNone(review["results"][0]["deposited_at"])
        self.assertIsNotNone(review["results"][0]["submitted_at"])
        self.assertIsNone(review["results"][0]["reviewed_at"])
        self.assertNotIn("Private", str(review))
        bank_transfer_service.confirm_notice(submitted.pk, reviewer=self.operator)
        self.assertEqual(self.read(self.ledger, status="review")["count"], 0)
        self.assertEqual(self.read(self.notices)["count"], 0)
        paid = self.read(self.ledger, status="paid")
        self.assertEqual(paid["summary"]["paid_amount"], bill.total_amount)
        self.assertEqual(paid["results"][-1]["notice_status"], "CONFIRMED")
        self.assertIsNotNone(paid["results"][-1]["reviewed_at"])

    def test_ledger_sums_distinct_attempts_filters_all_pages_and_protects_transaction_fields(self):
        current = self.invoice(self.school, status="PAID")
        self.tx(current, "FAILED")
        self.tx(current, "SUCCESS")
        self.tx(self.invoice(self.school, -1, status="PAID"), "PARTIALLY_REFUNDED", 10000)
        self.tx(self.invoice(self.school, -2, status="VOID"), "REFUNDED", 198000)
        self.invoice(self.school, -3, status="VOID")
        self.invoice(self.school, -4, status="PAID")
        oldest = self.invoice(self.school, -5)
        self.tx(oldest, "FAILED")
        self.tx(oldest, "FAILED")
        self.tx(self.invoice(self.other, -1), "SUCCESS")
        PaymentTransaction.objects.create(
            tenant=self.other, invoice=current, amount=1000000, status="SUCCESS",
        )
        data = self.read(self.ledger, page_size=1)
        self.assertEqual(data["count"], 6)
        self.assertTrue(data["next"])
        self.assertEqual(data["summary"], {
            "overdue_count": 1, "overdue_amount": 198000, "review_count": 0, "review_amount": 0,
            "paid_amount": 594000, "refunded_amount": 208000,
        })
        self.assertEqual(data["results"][0]["paid_amount"], 198000)
        for key in ("notice_status", "deposited_at", "submitted_at", "reviewed_at"):
            self.assertIsNone(data["results"][0][key])
        self.assertNotIn("Private", str(data))
        attempts = data["results"][0]["transactions"]
        self.assertEqual([tx["status"] for tx in attempts], ["SUCCESS", "FAILED"])
        self.assertEqual(set(attempts[0]), {"status", "amount", "processed_at", "refunded_amount", "refunded_at"})
        self.assertEqual(self.read(self.ledger, status="void")["count"], 1)
        self.assertEqual(self.read(self.ledger, status="paid")["results"][-1]["paid_amount"], 0)
        refunds = self.read(self.ledger, status="refunded")
        self.assertEqual(refunds["count"], 2)
        self.assertEqual(refunds["summary"]["paid_amount"], 396000)
        self.assertEqual(refunds["results"][0]["refunded_amount"], 10000)
        filtered = self.read(self.ledger, q=oldest.invoice_number.lower(),
                             **{"from": str(oldest.period_start), "to": str(oldest.period_start)})
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["summary"]["paid_amount"], 0)
        self.assertEqual(self.read(self.ledger, q="missing")["summary"]["overdue_amount"], 0)

    def test_bad_filters_and_bounded_query_count(self):
        for params in (
            {"status": "unknown"}, {"from": "2026-02-29"}, {"to": "20261220"},
            {"from": "2026-12-01", "to": "2026-11-30"}, {"q": "x" * 31},
            {"tenant": self.other.code}, {"status": ["paid", "open"]}, {"page_size": -1},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.get(self.ledger, self.owner, self.school, **params).status_code, 400)
        for offset in range(20):
            self.tx(self.invoice(self.school, -offset), "FAILED")
        scope = statement.statement_invoices(self.school, self.today, status="all", q="", start=None, end=None)
        with self.assertNumQueries(4):
            statement.statement_summary(scope, self.school)
            rows = statement.statement_rows(scope, self.school)
            self.assertEqual(len(StatementInvoiceSerializer(rows, many=True, context={"today": self.today}).data), 20)
