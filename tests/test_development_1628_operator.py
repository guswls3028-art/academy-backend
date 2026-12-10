"""Offline platform and image checks for the single reviewed 1628 recovery."""

import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from infra.operations.development_1628 import admission as approval, controller, document


# Freeze the six-image receipt at 96f94bfb so future releases cannot change this fixture.
RELEASE_SOURCE = "d2e551238847517abc79170cf75df919abc27322"
RELEASE_RUN = 48491741495
RELEASE_TAG = f"sha-{RELEASE_SOURCE}-run-{RELEASE_RUN}-1"
PRODUCT_HEAD = "99b89f102e32e7212ef08fb56aa868dd05ebe6e4"
HOST = "i-04c7fdf1b65483a23"
IMAGE_DIGESTS = {
    "academy-base": "sha256:b3477cd506e875bca1d325c39313ac0159963650bda5b3e6d5027d1aeb4e1543",
    "academy-api": "sha256:d05c5f1ad6329a602af108fe174cc7fbb8bb6c3ed4c607b4b34a4915263745a1",
    "academy-video-worker": "sha256:2dd995fc462f875f808275162bba74cb690bd6c4e2fe00a7b971c3bd617a6432",
    "academy-messaging-worker": "sha256:46be095763eee2a9de2098b097347e5af10355172ac3fa6f9e4cf19de7a24636",
    "academy-ai-worker-cpu": "sha256:fcb10e1511fa13af6a90118df01cff1fc56fbcf4709a1250aa7836fb58d50bdf",
    "academy-tools-worker": "sha256:bc04167f41eab9720b6e443afd03e120078ea886ed9bede55c8350d8ccd887fa",
}


class ExactRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.source, self.plan, self.doc = "e" * 40, "a" * 64, "b" * 64
        self.env = {"id": approval.ENVIRONMENT_ID, "name": "production"}
        self.now = datetime(2026, 12, 11, tzinfo=timezone.utc)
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
                    {"name": f"Authorize 1628 {self.plan} {self.doc}", "conclusion": "success"},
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

    def verify(self, plan=None, document_id=None):
        return approval.verify_approval(
            "12345", self.source, plan or self.plan, document_id or self.doc,
            read=self.responses.__getitem__, now=self.now,
        )

    def test_matching_platform_approval(self):
        self.assertEqual(approval.WORKFLOW, ".github/workflows/review-development-1628-recovery.yml")
        self.assertEqual(self.verify(), 12345)

    def test_review_must_cover_both_fingerprints_and_both_successful_jobs(self):
        for field in ("plan", "document_id"):
            with self.subTest(field=field), self.assertRaises(approval.RecoveryError):
                self.verify(**{field: "d" * 64})
        for job in self.responses[self.prefix + "/attempts/1/jobs?per_page=100"]["jobs"]:
            with (
                self.subTest(job=job["name"]),
                patch.dict(job, {"conclusion": "skipped"}),
                self.assertRaises(approval.RecoveryError),
            ):
                self.verify()

    def test_team_id_matching_the_approver_does_not_count_as_an_individual_reviewer(self):
        rule = self.responses["environments/production"]["protection_rules"][0]
        rule["reviewers"] = [{"type": "Team", "reviewer": {"id": 17}}, {"type": "User", "reviewer": {"id": 29}}]
        with self.assertRaises(approval.RecoveryError):
            self.verify()

    def test_rejects_wrong_case_expired_or_replayed_attempt_and_unapproved_caller(self):
        for key, value in (
            ("path", ".github/workflows/review-development-1596-recovery.yml"),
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
        return {
            "status": "successful",
            "complete": True,
            "schemaVersion": 1,
            "gitSha": RELEASE_SOURCE,
            "releaseImageTag": RELEASE_TAG,
            "generatedAt": "2026-12-10T07:44:52+00:00",
            "verifiedAt": "2026-12-10T08:14:06+00:00",
            "images": {
                repo: {"tag": RELEASE_TAG, "source": "built", "digest": value} for repo, value in IMAGE_DIGESTS.items()
            },
        }

    def test_release_binds_merged_product_successful_run_quality_and_ecr(self):
        manifest = self.manifest()
        run = {
            "event": "push",
            "path": ".github/workflows/v1-build-and-push-latest.yml",
            "head_branch": "main",
            "head_sha": RELEASE_SOURCE,
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        pr = {
            "merged": True, "base": {"ref": "main"}, "head": {"sha": PRODUCT_HEAD}, "merge_commit_sha": RELEASE_SOURCE
        }
        quality = {"head_sha": pr["head"]["sha"], "conclusion": "success"}
        images = {repo: {"imageDigest": value} for repo, value in IMAGE_DIGESTS.items()}

        def ecr_read(service, action, *args):
            self.assertEqual((service, action), ("ecr", "describe-images"))
            repo = args[args.index("--repository-name") + 1]
            self.assertIn("imageTag=" + RELEASE_TAG, args)
            return {"imageDetails": [images[repo]]}

        responses = {
            "pulls/916": pr,
            f"actions/runs/{RELEASE_RUN}": run,
            "actions/workflows/quality-gate.yml/runs?event=pull_request&head_sha=" + PRODUCT_HEAD: {
                "workflow_runs": [quality]
            },
        }
        with (
            patch.object(controller.Path, "read_text", return_value=json.dumps(manifest)),
            patch.object(controller, "api", side_effect=responses.__getitem__),
            patch.object(controller, "cmd") as git,
            patch.object(controller, "aws", side_effect=ecr_read) as ecr,
        ):
            self.assertEqual(document.RELEASE_PR, 916)
            self.assertEqual(controller.release(RELEASE_RUN), manifest)
            self.assertTrue(git.called)
            self.assertEqual(ecr.call_count, 6)
            for target, change in (
                (pr, {"merged": False}),
                (pr, {"merge_commit_sha": "b" * 40}),
                (run, {"run_attempt": 2}),
                (run, {"conclusion": "failure"}),
                (quality, {"conclusion": "failure"}),
                (images["academy-api"], {"imageDigest": "sha256:" + "0" * 64}),
            ):
                with patch.dict(target, change), self.assertRaises(approval.RecoveryError):
                    controller.release(RELEASE_RUN)

    def test_rejects_another_active_host_even_with_the_correct_release(self):
        host = {
            "InstanceId": HOST,
            "VpcId": "vpc-test",
            "Tags": [
                {"Key": "Project", "Value": "academy"},
                {"Key": "VerifiedReleaseId", "Value": RELEASE_TAG},
                {"Key": "ReleaseId", "Value": RELEASE_TAG},
            ],
            "SecurityGroups": [{"GroupName": "academy-v1-api-development-sg", "GroupId": "sg-test"}],
        }
        responses = {
            "describe-instances": {"Reservations": [{"Instances": [host]}]},
            "describe-security-groups": {"SecurityGroups": [{"VpcId": "vpc-test", "IpPermissions": []}]},
        }
        with patch.object(controller, "aws", side_effect=lambda service, action, *args: responses[action]):
            self.assertEqual(controller.active_instance(RELEASE_TAG), HOST)
            host["InstanceId"] = "i-00000000000000000"
            with self.assertRaises(approval.RecoveryError):
                controller.active_instance(RELEASE_TAG)

    def test_document_binds_fixed_images_and_only_accepts_narrow_data_parameters(self):
        receipt = self.manifest()
        data = json.loads(document.render(self.source, receipt))
        self.assertEqual(set(data["parameters"]), {"Stage", "Plan", "Review", "DocumentDigest"})
        self.assertTrue(all(spec["interpolationType"] == "ENV_VAR" for spec in data["parameters"].values()))
        self.assertEqual(data["parameters"]["Stage"]["allowedValues"], ["Plan", "Apply", "Inspect"])
        run = data["mainSteps"][0]["inputs"]["runCommand"][0]
        self.assertNotIn("{{ Plan }}", run)
        self.assertIn("academy-api python -", run)
        self.assertIn("47231040503", run)
        for field, value in (
            ("source", "prior-success"), ("digest", "sha256:" + "f" * 64), ("tag", RELEASE_TAG[:-1] + "2")
        ):
            with (
                self.subTest(field=field),
                patch.dict(receipt["images"]["academy-api"], {field: value}),
                self.assertRaises(approval.RecoveryError),
            ):
                document.render(self.source, receipt)
