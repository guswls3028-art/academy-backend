import json
from datetime import datetime, timezone
import unittest
from unittest.mock import patch


from infra.operations.development_1596 import admission as approval, document


class ExactRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.source, self.plan, self.doc = "e" * 40, "a" * 64, "b" * 64
        self.env = {"id": approval.ENVIRONMENT_ID, "name": "production"}
        self.now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        self.prefix = "actions/runs/12345"
        self.responses = {
            self.prefix: {
                "id": 12345,
                "event": "workflow_dispatch",
                "head_branch": "main",
                "head_sha": self.source,
                "path": approval.WORKFLOW,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
                "updated_at": self.now.isoformat(),
                "head_repository": {"full_name": approval.REPO},
            },
            "git/ref/heads/main": {"object": {"sha": self.source}},
            self.prefix + "/attempts/1/jobs?per_page=100": {
                "total_count": 2,
                "jobs": [
                    {"name": "Check the two exact review fingerprints", "conclusion": "success"},
                    {"name": f"Authorize 1596 {self.plan} {self.doc}", "conclusion": "success"},
                ],
            },
            self.prefix + "/approvals": [{"state": "approved", "user": {"id": 17}, "environments": [self.env]}],
            "environments/production": {
                **self.env,
                "protection_rules": [
                    {"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"id": 17}}]}
                ],
            },
        }

    def verify(self, plan=None):
        return approval.verify_approval(
            "12345", self.source, plan or self.plan, self.doc, read=self.responses.__getitem__, now=self.now
        )

    def test_matching_platform_approval(self):
        self.assertEqual(self.verify(), 12345)

    def test_rejects_different_plan_expired_or_replayed_attempt_and_unapproved_caller(self):
        with self.assertRaises(approval.RecoveryError):
            self.verify("d" * 64)
        for key, value in (
            ("run_attempt", 2),
            ("updated_at", "2026-12-01T01:00:00Z"),
            ("head_branch", "feature"),
            ("event", "pull_request"),
            ("conclusion", "cancelled"),
        ):
            with (
                self.subTest(key=key),
                patch.dict(self.responses[self.prefix], {key: value}),
                self.assertRaises(approval.RecoveryError),
            ):
                self.verify()
        for field, value in (("state", "rejected"), ("user", {"id": 29}), ("environments", [])):
            with (
                self.subTest(field=field),
                patch.dict(self.responses[self.prefix + "/approvals"][0], {field: value}),
                self.assertRaises(approval.RecoveryError),
            ):
                self.verify()
        self.responses[self.prefix + "/approvals"] = []
        with self.assertRaises(approval.RecoveryError):
            self.verify()

    def test_document_binds_fixed_images_and_only_accepts_narrow_data_parameters(self):
        images = {
            svc: {
                "repository": repo,
                "digest": "sha256:" + "a" * 64,
                "reused": False,
                "sourceSha": document.SOURCE,
                "tag": f"qa-pr-897-{document.SOURCE}-run-77-1",
            }
            for svc, (_, repo) in document.SERVICES.items()
        }
        receipt = {
            "kind": "candidate-build-only-qa-images",
            "complete": True,
            "schemaVersion": 1,
            "qualityRunAttempt": 1,
            "prNumber": 897,
            "sourceSha": document.SOURCE,
            "qualityRunId": 46755440035,
            "runAttempt": 1,
            "runId": 77,
            "images": {"base": {}, **images},
        }
        data = json.loads(document.render(self.source, receipt))
        self.assertEqual(set(data["parameters"]), {"Stage", "Plan", "Review", "DocumentDigest"})
        self.assertTrue(all(spec["interpolationType"] == "ENV_VAR" for spec in data["parameters"].values()))
        self.assertEqual(data["parameters"]["Stage"]["allowedValues"], ["Plan", "Apply", "Inspect"])
        run = data["mainSteps"][0]["inputs"]["runCommand"][0]
        self.assertNotIn("{{ Plan }}", run)
        self.assertIn("academy-api python -", run)
        receipt["images"]["api"]["reused"] = True
        with self.assertRaises(approval.RecoveryError):
            document.render(self.source, receipt)
