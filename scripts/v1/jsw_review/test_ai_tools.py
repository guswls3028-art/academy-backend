import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import ai_tools as workers
finally:
    sys.path.pop(0)


class WorkerInfrastructureTests(TestCase):
    def test_queue_model_and_secrets_are_scoped_to_their_process(self):
        for kind in workers.REPOSITORIES:
            resources = workers.worker_roles(kind)
            task = resources["Task"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
            self.assertEqual(task[0]["Resource"].split(":")[-1], workers.PREFIX + kind)
            expected = [*workers.CONSUME, "sqs:SendMessage"] if kind=="messaging" else workers.CONSUME
            self.assertEqual(task[0]["Action"], expected)
            self.assertNotIn("sqs:SendMessage", workers.CONSUME)
            if kind == "ai":
                self.assertEqual(task[1]["Resource"], workers.PROFILE_ARN)
                self.assertEqual(task[2]["Resource"], workers.FOUNDATION_ARNS)
                self.assertEqual(task[2]["Condition"]["StringEquals"]["bedrock:InferenceProfileArn"], workers.PROFILE_ARN)
            else:
                self.assertEqual(len(task), 1)
            execution = resources["Execution"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
            self.assertEqual({a.rsplit("/", 1)[1] for a in execution[0]["Resource"]}, {"db", "db-client", "app", "r2", "redis-password"})
            self.assertEqual(resources["OverdueWork"]["Properties"]["Dimensions"][0]["Value"], workers.PREFIX + kind)

    def test_task_does_not_inherit_api_secrets_or_the_public_connector(self):
        for kind in workers.REPOSITORIES:
            containers = [
                {"name": name, "logConfiguration": {"options": {}}}
                for name in ("configure-pool", "db-proxy", "api", "connector")
            ]
            containers[2].update(environment=[{"name": "PRODUCTION_DB_NAME", "value": "production"},
                                               {"name": "API_ONLY", "value": "foreign"}])
            artifact = {"sourceSha": "candidate", "images": {kind: {
                "sourceSha": "candidate", "repository": workers.REPOSITORIES[kind], "digest": "sha256:example",
            }}}
            with patch.object(workers, "scan", return_value="owned@sha256:example"), patch.object(
                workers, "task_definition", return_value={"containerDefinitions": containers}
            ), patch.object(workers, "private_cache", return_value=({"REDIS_TLS": "true"}, "/academy/jsw-review/redis-password")):
                result = workers.worker_definition(Mock(), artifact, kind)
            self.assertTrue(result["taskRoleArn"].endswith(f"/academy-jsw-review-{kind}-task"))
            self.assertEqual([c["name"] for c in result["containerDefinitions"]], ["configure-pool", "db-proxy", kind])
            consumer = result["containerDefinitions"][-1]
            self.assertEqual({m["sourceVolume"] for m in consumer["mountPoints"]}, {"tmp", "client"})
            self.assertEqual({s["name"] for s in consumer["secrets"]}, {"JSW_APP_KEYS", "JSW_R2_KEYS", "DB_PASSWORD", "REDIS_PASSWORD"})
            self.assertNotIn("API_ONLY", [e["name"] for e in consumer["environment"]])
            compile(consumer["command"][0], f"{kind}_entrypoint", "exec")

    def test_wrong_artifact_fails_before_reading_any_runtime_configuration(self):
        with self.assertRaisesRegex(ValueError, "provenance"):
            workers.worker_definition(Mock(), {"sourceSha": "new", "images": {"tools": {
                "sourceSha": "old", "repository": workers.REPOSITORIES["tools"],
            }}}, "tools")
