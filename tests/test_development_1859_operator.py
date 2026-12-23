"""Offline platform and image checks for the single reviewed 1859 recovery."""

from base64 import b64decode
import hashlib
import json
import unittest
import zlib
from datetime import datetime, timezone
from unittest.mock import patch

from infra.operations.development_1859 import admission as approval, controller, document


# Frozen from the immutable build report. Tests must not track unrelated future main manifests.
BASE_TAG = "sha-87c2e079f7daaf2b9feab3fc6d7c251db6030d1c-run-49676859965-1"
IMAGES = {
    "academy-base": "sha256:c7d99933c845da1f6577b3785c5c2120399a6b2ebf9ab767315dcd239a74806b",
    "academy-api": "sha256:28e5ab48d92582a51945d684be08f1964e797565d4086f9a30dbf2b44617fef5",
    "academy-video-worker": "sha256:bdaa20528e581c0be60edcfae227272f0104fc35eef295c205d83c9a3c14fac2",
    "academy-messaging-worker": "sha256:695f1a66f3b924572d6a6f96879dfe71a77600fb3ef8c38d9cfdb03acbb436ad",
    "academy-ai-worker-cpu": "sha256:5ce49aba5a8f5d76b89e7d936132feabe4655be97e1615bd673956ad3b39662b",
    "academy-tools-worker": "sha256:9fb61dc8bf092411278c657804fc8da990395df89d43098cee14c260356c22d0",
}


class ExactRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.source, self.plan, self.doc = "e" * 40, "a" * 64, "b" * 64
        self.env = {"id": approval.ENVIRONMENT_ID, "name": "production"}
        self.now = datetime(2026, 12, 23, tzinfo=timezone.utc)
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
                    {"name": f"Authorize 1859 {self.plan} {self.doc}", "conclusion": "success"},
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
        self.assertEqual(approval.WORKFLOW, ".github/workflows/review-development-1859-recovery.yml")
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
            "schemaVersion": 1, "status": "successful", "complete": True, "verifiedAt": self.now.isoformat(),
            "gitSha": document.RELEASE_SOURCE, "releaseImageTag": document.RELEASE,
            "images": {
                repo: {
                    "tag": BASE_TAG if repo == "academy-base" else document.RELEASE,
                    "source": "prior-success" if repo == "academy-base" else "built", "digest": value,
                }
                for repo, value in IMAGES.items()
            },
        }

    def test_release_and_every_image_are_pinned(self):
        manifest = self.manifest()
        document.validate_manifest(manifest)
        for key, value in (("gitSha", self.source), ("complete", False), ("verifiedAt", None), ("status", "candidate")):
            with self.subTest(key=key), patch.dict(manifest, {key: value}), self.assertRaises(approval.RecoveryError):
                document.validate_manifest(manifest)
        for repo in IMAGES:
            with patch.dict(manifest["images"][repo], {"tag": "newer"}), self.assertRaises(approval.RecoveryError):
                document.validate_manifest(manifest)
            with patch.dict(manifest["images"][repo], {"digest": "sha256:" + "a"*64}), self.assertRaises(approval.RecoveryError):
                document.validate_manifest(manifest)

    def test_product_success_and_interrupted_frontend_are_both_required(self):
        manifest = self.manifest()
        run = dict(id=document.RELEASE_RUN, head_sha=document.RELEASE_SOURCE, event="push", head_branch="main",
                   run_attempt=1, head_repository={"full_name": controller.REPO}, status="completed",
                   conclusion="success", path=".github/workflows/" + controller.DEPLOY_WORKFLOW)
        original = {**run, "id": 51312132544, "head_sha": controller.FRONTEND_SOURCE, "conclusion": "failure",
                    "head_repository": {"full_name": controller.FRONTEND},
                    "path": ".github/workflows/" + controller.QUALITY_WORKFLOW}
        pr = dict(merged=True, merge_commit_sha=document.RELEASE_SOURCE, base={"ref": "main"}, head={"sha": "f" * 40})
        quality = dict(head_sha=pr["head"]["sha"], conclusion="success")
        responses = {
            (controller.REPO, f"actions/runs/{document.RELEASE_RUN}"): run,
            (controller.REPO, "pulls/967"): pr,
            (controller.REPO, "actions/workflows/quality-gate.yml/runs?event=pull_request&head_sha=" + pr["head"]["sha"]):
                {"workflow_runs": [quality]},
            (controller.FRONTEND, "actions/runs/51312132544/attempts/1"): original,
        }

        def ecr(service, action, flag, repo, ids, tag):
            self.assertEqual((service, action, flag, ids), ("ecr", "describe-images", "--repository-name", "--image-ids"))
            self.assertEqual(tag, "imageTag=" + manifest["images"][repo]["tag"])
            return {"imageDetails": [{"imageDigest": IMAGES[repo]}]}

        with (
            patch.object(controller.Path, "read_bytes", return_value=json.dumps(manifest).encode()),
            patch.object(controller, "api", side_effect=lambda path, repo=controller.REPO: responses[(repo, path)]),
            patch.object(controller, "aws", side_effect=ecr) as images,
            patch.object(controller, "command") as command,
        ):
            self.assertEqual(controller.release(document.RELEASE_RUN, self.source), manifest)
            command.assert_called_once_with("git", "-C", str(document.ROOT), "merge-base", "--is-ancestor",
                                            document.RELEASE_SOURCE, self.source)
            self.assertEqual(images.call_count, len(IMAGES))
            for row, change in ((run, {"conclusion": "failure"}), (run, {"status": "in_progress"}),
                                (pr, {"merged": False}), (quality, {"conclusion": "skipped"}),
                                (original, {"head_sha": self.source}), (original, {"conclusion": "success"})):
                with patch.dict(row, change), self.assertRaises(approval.RecoveryError):
                    controller.release(document.RELEASE_RUN, self.source)

    def test_exact_program_is_bundled_in_one_fixed_document(self):
        manifest = self.manifest()
        raw = document.render(self.source, manifest)
        self.assertEqual(raw, document.render(self.source, manifest))
        self.assertLess(len(raw), 65536)
        doc = json.loads(raw)
        self.assertEqual(set(doc["parameters"]), {"Stage", "Plan", "DocumentDigest", "Review"})
        self.assertEqual(doc["parameters"]["Stage"]["allowedValues"], ["Plan", "Apply", "Inspect"])
        script, = doc["mainSteps"][0]["inputs"]["runCommand"]
        self.assertNotIn("{{", script)
        self.assertIn(document.HOST, script)
        self.assertIn("docker exec -i", script)
        self.assertNotIn("docker stop", script)
        api = script.split("<<'REVIEWED_1859'\n")[1].split("\nREVIEWED_1859")[0]
        compile(api, "api", "exec")
        compile(script.split("<<'NO_ACTIVE_1859'\n")[1].split("\nNO_ACTIVE_1859")[0], "idle", "exec")
        images, payload = document.bundle(self.source, manifest)
        self.assertIn(payload, api)
        for uri in images.values():
            self.assertIn(uri, script)
        files = json.loads(zlib.decompress(b64decode(payload, validate=True)))
        binding = json.loads(files.pop("binding.json"))
        self.assertEqual(binding["source"], self.source)
        self.assertEqual(binding["original_host"], document.ORIGINAL_HOST)
        self.assertEqual(binding["case_program"], approval.digest(files))
        self.assertEqual(hashlib.sha256(files["case.json"].encode()).hexdigest(),
                         "fb24a82f507c547f4b462fb68a1b3db729eba5a9061cd6090d23e82b1c745c48")
        self.assertEqual(set(files), {"case.json", "census.py", "admission.py", "operation.py", "scope.py"})
        for name, body in files.items():
            path = document.HERE.parent / "development_1628/census.py" if name == "census.py" else document.HERE / name
            self.assertEqual(body, path.read_text(encoding="utf8"))
            if name.endswith(".py"):
                compile(body, name, "exec")
        with patch.object(document, "CASE_DIGEST", "x"), self.assertRaisesRegex(approval.RecoveryError, "incident"):
            document.render(self.source, manifest)

    def test_stage_requires_the_expected_plan_and_review(self):
        expected = {
            "Plan": dict(run=51312132544, targets=[1859, 1860], delete_rows=878, users=48, jobs=45,
                         mock_delivery=34, remaining_files=86),
            "Apply": dict(deleted=878, files=0),
            "Inspect": dict(deleted=878, files=0, review=123, tenants=0, users=0, tokens=0, jobs=0, results=0,
                            cache=0, processes=0, listeners=0, common_visible=0),
        }
        for stage, plan, review in (("Plan", "none", "none"), ("Apply", self.plan, "123"), ("Inspect", self.plan, "none")):
            approval.validate_request(stage, plan, self.doc, review)
            result = {"stage": stage, "plan": self.plan, "retained": 25, **expected[stage]}
            approval.validate_result(result, stage, plan)
            for key in result:
                with self.subTest(stage=stage, key=key), self.assertRaises(approval.RecoveryError):
                    approval.validate_result({k: v for k, v in result.items() if k != key}, stage, plan)
            if stage == "Inspect":
                with self.assertRaises(approval.RecoveryError):
                    approval.validate_result({**result, "listeners": 1}, stage, plan)
        for stage, plan, review in (("Plan", self.plan, "none"), ("Apply", "none", "123"),
                                   ("Apply", self.plan, "none"), ("Inspect", "none", "none"),
                                   ("Inspect", self.plan, "123"), ("other", self.plan, "123")):
            with self.assertRaises(approval.RecoveryError):
                approval.validate_request(stage, plan, self.doc, review)
        with self.assertRaises(approval.RecoveryError):
            approval.validate_result({"stage": "Inspect", "plan": self.doc}, "Inspect", self.plan)

    def test_old_host_requires_positive_termination_evidence(self):
        old = {"InstanceId": document.ORIGINAL_HOST, "State": {"Name": "terminated"}}
        with patch.object(controller, "instances", return_value=[old]):
            controller.original_terminated()
            old["State"]["Name"] = "running"
            with self.assertRaises(approval.RecoveryError):
                controller.original_terminated()
        record = {"eventSource": "ec2.amazonaws.com", "eventName": "TerminateInstances",
                  "recipientAccountId": document.ACCOUNT, "awsRegion": document.REGION,
                  "responseElements": {"instancesSet": {"items": [
                      {"instanceId": document.ORIGINAL_HOST, "currentState": {"name": "shutting-down"}},
                  ]}}}
        event = {"EventName": "TerminateInstances", "CloudTrailEvent": json.dumps(record)}
        with patch.object(controller, "instances", return_value=[]), patch.object(controller, "aws") as aws:
            aws.return_value = {"Events": []}
            with self.assertRaisesRegex(RuntimeError, "not_proven"):
                controller.original_terminated()
            aws.return_value = {"Events": [event]}
            controller.original_terminated()
            event["CloudTrailEvent"] = event["CloudTrailEvent"].replace(document.ORIGINAL_HOST, document.HOST)
            with self.assertRaisesRegex(RuntimeError, "not_proven"):
                controller.original_terminated()

    def test_single_verified_host_is_protected_and_isolated(self):
        tags = {"ManagedBy": "academy-api-development", "Project": "academy", "Environment": "development",
                "Lifecycle": "active", "ReleaseId": document.RELEASE, "VerifiedReleaseId": document.RELEASE}
        host = {"InstanceId": document.HOST, "State": {"Name": "running"}, "VpcId": "vpc",
                "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
                "SecurityGroups": [{"GroupName": "academy-v1-api-development-sg", "GroupId": "sg"}]}
        group = {"VpcId": "vpc", "IpPermissions": []}
        results = {"describe-security-groups": {"SecurityGroups": [group]},
                   "describe-instance-attribute": {"DisableApiTermination": {"Value": True}}}
        with patch.object(controller, "instances", return_value=[host]) as hosts, patch.object(
            controller, "aws", side_effect=lambda _, action, *args: results[action],
        ):
            controller.verify_host()
            for difference in ({"InstanceId": document.ORIGINAL_HOST}, {"Tags": host["Tags"][:-1]}):
                with patch.dict(host, difference), self.assertRaises(approval.RecoveryError):
                    controller.verify_host()
            with patch.dict(group, {"IpPermissions": [{}]}), self.assertRaises(approval.RecoveryError):
                controller.verify_host()
            hosts.return_value = [host, host]
            with self.assertRaises(approval.RecoveryError):
                controller.verify_host()

    def test_frontend_backend_sessions_and_worker_contention_all_block(self):
        for busy in (controller.FRONTEND, controller.REPO):
            with patch.object(controller, "api", side_effect=lambda path, repo: {
                "total_count": int(repo == busy), "workflow_runs": [],
            }), patch.object(controller, "aws") as aws, self.assertRaises(approval.RecoveryError):
                controller.idle()
            aws.assert_not_called()

        for blocker in ("none", "get-queue-attributes", "list-commands", "describe-sessions"):
            def response(_, action, *args):
                if action == "get-queue-url":
                    return {"QueueUrl": f"https://test/{document.ACCOUNT}/" + args[-1]}
                if action == "get-queue-attributes":
                    return {"Attributes": {key: str(int(action == blocker)) for key in args[-3:]}}
                if action == "list-commands":
                    return ["InProgress" if action == blocker else "Success"]
                self.assertEqual(action, "describe-sessions")
                return int(action == blocker)

            with patch.object(controller, "api", return_value={"total_count": 0, "workflow_runs": []}), patch.object(
                controller, "aws", side_effect=response,
            ):
                if blocker == "none":
                    controller.idle()
                else:
                    with self.subTest(blocker=blocker), self.assertRaises(approval.RecoveryError):
                        controller.idle()

    def test_registration_is_private_fixed_and_immutable(self):
        info = {"Owner": document.ACCOUNT, "Name": document.NAME, "DocumentType": "Command", "Status": "Active",
                "HashType": "Sha256", "Hash": self.doc, "DocumentVersion": "1", "DefaultVersion": "1", "LatestVersion": "1"}
        results = {"describe-document": {"Document": info}, "get-document": {"Content": "{}"},
                   "describe-document-permission": {"AccountIds": []},
                   "list-documents": {"DocumentIdentifiers": [{"Name": document.NAME}]}}
        with patch.object(controller, "aws", side_effect=lambda _, action, *args: results[action]):
            self.assertEqual(controller.register(b"{}"), self.doc)
            with self.assertRaisesRegex(approval.RecoveryError, "differs"):
                controller.register(b'{"changed": true}')
            with patch.dict(info, {"LatestVersion": "2"}), self.assertRaisesRegex(approval.RecoveryError, "version"):
                controller.registered(b"{}")
            results["describe-document-permission"]["AccountIds"] = ["All"]
            with self.assertRaisesRegex(approval.RecoveryError, "share"):
                controller.registered(b"{}")

    def test_lock_failure_precedes_any_mutation(self):
        with patch.object(controller, "assert_lock", side_effect=RuntimeError("lock")), patch.object(controller, "aws") as aws:
            with self.assertRaisesRegex(RuntimeError, "lock"):
                controller.invoke("Apply", self.plan, "12345", self.doc)
            aws.assert_not_called()
