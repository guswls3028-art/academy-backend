import json
from datetime import datetime, timezone
import unittest
from unittest.mock import patch


from infra.operations.development_1596 import admission as approval, controller, document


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

    def manifest(self):
        tag = f"sha-{self.source}-run-77-1"
        repos = {repo for _, repo in document.SERVICES.values()} | {"academy-base", "academy-video-worker"}
        return {
            "status": "successful",
            "complete": True,
            "schemaVersion": 1,
            "gitSha": self.source,
            "releaseImageTag": tag,
            "verifiedAt": self.now.isoformat(),
            "images": {repo: {"tag": tag, "source": "built", "digest": "sha256:" + "a" * 64} for repo in repos},
        }

    def test_release_binds_merged_product_successful_run_quality_and_ecr(self):
        manifest = self.manifest()
        run = {
            "event": "push",
            "path": ".github/workflows/v1-build-and-push-latest.yml",
            "head_branch": "main",
            "head_sha": self.source,
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        pr = {"merged": True, "base": {"ref": "main"}, "head": {"sha": "f" * 40}, "merge_commit_sha": self.source}
        quality = {"head_sha": pr["head"]["sha"], "conclusion": "success"}
        image = {"imageDigest": manifest["images"]["academy-api"]["digest"]}
        responses = {
            "pulls/899": pr,
            "actions/runs/77": run,
            "actions/workflows/quality-gate.yml/runs?event=pull_request&head_sha=" + "f" * 40: {
                "workflow_runs": [quality]
            },
        }
        with (
            patch.object(controller.Path, "read_text", return_value=json.dumps(manifest)),
            patch.object(controller, "api", side_effect=responses.__getitem__),
            patch.object(controller, "cmd") as git,
            patch.object(controller, "aws", return_value={"imageDetails": [image]}) as ecr,
        ):
            self.assertEqual(controller.release(77), manifest)
            self.assertEqual(git.call_count, 2)
            self.assertEqual(ecr.call_count, 6)
            for target, change in (
                (pr, {"merged": False}),
                (pr, {"merge_commit_sha": "b" * 40}),
                (run, {"run_attempt": 2}),
                (run, {"conclusion": "failure"}),
                (quality, {"conclusion": "failure"}),
                (image, {"imageDigest": "wrong"}),
            ):
                with patch.dict(target, change), self.assertRaises(approval.RecoveryError):
                    controller.release(77)

    def test_document_binds_fixed_images_and_only_accepts_narrow_data_parameters(self):
        receipt = self.manifest()
        data = json.loads(document.render(self.source, receipt))
        self.assertEqual(set(data["parameters"]), {"Stage", "Plan", "Review", "DocumentDigest"})
        self.assertTrue(all(spec["interpolationType"] == "ENV_VAR" for spec in data["parameters"].values()))
        self.assertEqual(data["parameters"]["Stage"]["allowedValues"], ["Plan", "Apply", "Inspect"])
        run = data["mainSteps"][0]["inputs"]["runCommand"][0]
        self.assertNotIn("{{ Plan }}", run)
        self.assertIn("academy-api python -", run)
        receipt["images"]["academy-api"]["source"] = "prior-success"
        with self.assertRaises(approval.RecoveryError):
            document.render(self.source, receipt)
