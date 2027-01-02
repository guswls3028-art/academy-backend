import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

from scripts.v1 import recover_weekly_guide_failure as recovery


class WrongNoteDevelopmentReleaseContract(unittest.TestCase):
    root = Path(__file__).resolve().parents[2]

    def test_gate_is_after_blue_green_and_before_preprod(self):
        workflow = yaml.safe_load((self.root / ".github/workflows/v1-build-and-push-latest.yml").read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        steps = jobs["verify-api-development"]["steps"]
        deploy = next(i for i, s in enumerate(steps) if "./scripts/v1/deploy-api-development.ps1" in s.get("run", ""))
        smoke = next(i for i, s in enumerate(steps) if "./scripts/v1/run-wrong-note-development-smoke.ps1" in s.get("run", ""))
        self.assertGreater(smoke, deploy)
        self.assertIn("verify-api-development", jobs["verify-api-preprod"]["needs"])
        self.assertIn("wrong_note_smoke == 'true'", steps[smoke]["if"])
        self.assertIn("deployment_lock.py renew", steps[smoke]["run"])
        detect = next(s["run"] for s in jobs["detect-changes"]["steps"] if s.get("id") == "changes")
        for entry, end in (('if [ "${{ github.event_name }}" = "workflow_dispatch" ]; then', "exit 0"),
                           ("force_full_build() {", "exit 0")):
            branch = detect.split(entry, 1)[1].split(end, 1)[0]
            self.assertIn('echo "wrong_note_smoke=true"', branch)
            self.assertIn('echo "build_tools=true"', branch)
            self.assertIn('echo "weekly_guide_smoke=true"', branch)
        weekly = next(i for i, step in enumerate(steps) if "-WeeklyGuides" in step.get("run", ""))
        self.assertGreater(weekly, deploy)
        self.assertIn("weekly_guide_smoke == 'true'", steps[weekly]["if"])
        self.assertIn("deployment_lock.py renew", steps[weekly]["run"])
        self.assertIn("weekly_guide_development_scenario", detect)
        self.assertIn("class_attendance_delivery", detect)
        recovery = next(line for line in detect.splitlines() if "owner_recovery_development_scenario" in line)
        rule = recovery.split("'")[1]
        for path in ("auth_urls", "views/owner_recovery", "models/owner_recovery", "services/owner_recovery",
                     "services/owner_recovery_development_scenario", "management/commands/setup_ymath_realuse_scenario"):
            self.assertRegex(f"apps/core/{path}.py", rule)

        tuition = next(line for line in detect.splitlines() if "payment_receipt_development_scenario" in line)
        for path in ("domains/fees/services/__init__", "domains/messaging/jsw_receipt",
                     "support/fees/service_dependencies", "support/messaging/fee_receipt",
                     "worker/messaging_worker/payment_qa_ack", "core/services/payment_receipt_development_scenario"):
            self.assertRegex(f"apps/{path}.py", tuition.split("'")[1])

    def test_legacy_rejection_requires_definitive_pre_provider_evidence(self):
        fields = dict(status="failed", success=False, failure_reason=recovery.REASON, amount_deducted=0,
                      claimed_at=None, provider_message_id="", provider_reference_kind=None, origin_type="",
                      origin_id="", business_idempotency_key="", recipient_fingerprint="")
        recovery.require_unclaimed_rejection(SimpleNamespace(**fields))
        for field, value in dict(status="ambiguous", success=True, failure_reason="other", amount_deducted=1,
                                 claimed_at=True, provider_message_id="mock-1", provider_reference_kind="message",
                                 origin_type="other", origin_id="other", business_idempotency_key="other",
                                 recipient_fingerprint="other").items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                recovery.require_unclaimed_rejection(SimpleNamespace(**dict(fields, **{field: value})))

    def test_both_hwpx_form_modes_and_journal_require_four_distinct_receipts(self):
        controller = (self.root / "scripts/v1/run-wrong-note-development-smoke.ps1").read_text(encoding="utf-8")
        self.assertIn("@($receipt.jsw.acknowledged_form_jobs | Sort-Object -Unique).Count -ne 4", controller)
        self.assertIn("@($receipt.jsw.acknowledged_excel_roster | Where-Object { $_ } | Sort-Object -Unique).Count -ne 6", controller)

    def test_recovery_is_independent_of_candidate_promotion(self):
        controller = (self.root / "scripts/v1/run-wrong-note-development-smoke.ps1").read_text(encoding="utf-8")
        workflow = (self.root / ".github/workflows/v1-build-and-push-latest.yml").read_text(encoding="utf-8")
        self.assertNotIn("WeeklyGuideRecovery", workflow)
        self.assertIn(recovery.RELEASE, controller)
        for guard in ("i-00ab0b6903c2fafbf", "WEEKLY_GUIDE_REJECTION_", "WEEKLY_GUIDE_REAL_USE_PASS",
                      '$receipt.mock_calls -ne 4', '$receipt.deleted_mock_receipts -ne 5', '$receipt.contact_rejections -ne 1',
                      '$payments.acks -ne 2', '$payments.deduplicated -ne 1', '$payments.deleted_mock_receipts -ne 2',
                      '$receipt.remaining.payment_receipts -ne 0'):
            self.assertIn(guard, controller)


if __name__ == "__main__":
    unittest.main()
