from pathlib import Path
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import video_jobs
    from deploy import container
finally:
    sys.path.pop(0)


class ReviewVideoContracts(TestCase):
    def test_canary_supplies_the_parameter_referenced_by_the_job_definition(self):
        aws = Mock()
        submit = aws.client.return_value.submit_job
        submit.return_value = {"jobId": "synthetic-check"}
        sha = "a" * 40
        definition = video_jobs.FAMILY + ":1"
        result = {"status": "SUCCEEDED", "ecsProperties": {"taskProperties": [{"containers": []}]}}
        with (
            patch.object(video_jobs, "session", return_value=aws),
            patch.object(video_jobs, "receipt", return_value=({"sourceSha": sha}, {"headRefOid": sha})),
            patch.object(video_jobs, "matched"),
            patch.object(video_jobs, "locked", return_value=nullcontext(lambda: None)),
            patch.object(video_jobs, "wait_job", return_value=result),
        ):
            video_jobs.main(SimpleNamespace(action="canary", run=1, product=None, definition=definition))
        request = submit.call_args.kwargs
        encoder, = request["ecsPropertiesOverride"]["taskProperties"][0]["containers"]
        self.assertEqual(encoder["command"], [request["parameters"]["job_id"]])
        self.assertEqual(request["parameters"]["job_id"], "check")

    def test_fargate_request_matches_wire_shape_and_scopes_credentials(self):
        import boto3
        from botocore.validate import validate_parameters

        c = [container(n, "repo@sha256:" + "a" * 64, 512) for n in ["configure-pool", "db-proxy", "api", "connector"]]
        c[0].update(
            entryPoint=["python", "-B", "-c"],
            command=["init"],
            environment=[{"name": "RDS_ENDPOINT", "value": "review-db"}, {"name": "RDS_TRUST_BUNDLE", "value": "pem"}],
            essential=False,
            secrets=[{"name": "JSW_PROXY_DATABASE", "valueFrom": "isolated-database"}],
        )
        c[2]["environment"] = [{"name": "PRODUCTION_DB_NAME", "value": "deny-target"}]
        config = {
            "containerDefinitions": c,
            "volumes": [{"name": n} for n in ["proxy", "client", "tmp"]],
            "runtimePlatform": {"operatingSystemFamily": "LINUX", "cpuArchitecture": "ARM64"},
        }
        with (
            patch.object(video_jobs, "inputs", return_value=("api", "codec", {}, "tag")),
            patch.object(video_jobs, "scan", return_value="codec@sha256:" + "b" * 64),
            patch.object(video_jobs, "task_definition", return_value=config),
            patch.object(
                video_jobs, "private_cache", return_value=({"REDIS_TLS": "true"}, "/academy/jsw-review/redis-password")
            ),
        ):
            spec = video_jobs.job_spec(Mock(), {"sourceSha": "a" * 40}, None)
        shape = boto3.Session()._session.get_service_model("batch").operation_model("RegisterJobDefinition").input_shape
        validate_parameters(spec, shape)
        init, pool, encoder = spec["ecsProperties"]["taskProperties"][0]["containers"]
        self.assertEqual([c["essential"] for c in (init, pool, encoder)], [False, False, True])
        self.assertEqual(encoder["command"], ["Ref::job_id"])
        self.assertEqual(
            {s["name"] for s in encoder["secrets"]}, {"REDIS_PASSWORD", "JSW_APP_KEYS", "JSW_R2_KEYS", "DB_PASSWORD"}
        )
        self.assertEqual({m["sourceVolume"] for m in encoder["mountPoints"]}, {"tmp", "client"})
        self.assertEqual(init["image"], encoder["image"])
        self.assertEqual(init["command"], ["configure-pool"])
        self.assertEqual(init["environment"], [{"name": "RDS_ENDPOINT", "value": "review-db"}])

    def test_only_versioned_review_definition_gets_submit_permission(self):
        for definition in (
            video_jobs.FAMILY,
            video_jobs.FAMILY + ":latest",
            video_jobs.FAMILY.replace("development-jsw-review", "prod") + ":1",
        ):
            with self.subTest(definition=definition), self.assertRaises(AssertionError):
                video_jobs.bind(definition, "a" * 40)
        valid = video_jobs.FAMILY + ":2"
        resources = video_jobs.bind(valid, "a" * 40)
        submit, cancel, tag = resources["Admission"]["Properties"]["PolicyDocument"]["Statement"]
        self.assertEqual(submit["Resource"], [video_jobs.QUEUE_ARN, valid, video_jobs.JOB])
        self.assertEqual(cancel["Condition"]["StringEquals"]["aws:ResourceTag/ManagedBy"], "academy-jsw-review")
        self.assertEqual(tag["Resource"], [video_jobs.QUEUE_ARN, valid])
        self.assertEqual(set(tag["Condition"]["ForAllValues:StringEquals"]["aws:TagKeys"]), {"Tenant", "ManagedBy"})
