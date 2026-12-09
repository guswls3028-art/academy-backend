"""Check the precise read-only AWS API surface without credentials or network access."""

import json
import unittest
from pathlib import Path

from botocore.session import Session
from botocore.validate import validate_parameters


HERE = Path(__file__).resolve().parents[1] / "infra" / "operations" / "development_1662"
HOST = "i-0e4c1c879b9d39ecf"
ACCOUNT = "809466760795"
RELEASE = "sha-bece8b04f01e2c8f03519bef90ddcaa956022a33-run-48025952860-1"
DIGEST = "sha256:7f0c5a245f88665a041a98b31113428cc41643e25baa7d7a7b10b5b1b2b5c01b"


class PreflightDocumentTests(unittest.TestCase):
    def setUp(self):
        self.raw = (HERE / "control_plane_preflight.json").read_text(encoding="utf-8")
        self.doc = json.loads(self.raw)
        self.steps = self.doc["mainSteps"]

    def test_only_fixed_assertions_without_parameters_or_role_changes(self):
        self.assertEqual(set(self.doc), {"schemaVersion", "description", "mainSteps"})
        self.assertEqual(self.doc["schemaVersion"], "0.3")
        self.assertNotIn("{{", self.raw)
        self.assertEqual(len(self.steps), 3)
        expected = [
            ("sts", "GetCallerIdentity", "$.Account", ACCOUNT),
            ("ec2", "DescribeInstances", "$.Reservations[0].Instances[0].InstanceId", HOST),
            ("ecr", "DescribeImages", "$.imageDetails[0].imageDigest", DIGEST),
        ]
        session = Session()
        for step, (service, api, selector, value) in zip(self.steps, expected):
            with self.subTest(api=api):
                self.assertEqual(set(step), {"name", "action", "onFailure", "inputs"})
                self.assertEqual(step["action"], "aws:assertAwsResourceProperty")
                self.assertEqual(step["onFailure"], "Abort")
                inputs = step["inputs"].copy()
                self.assertEqual(inputs.pop("Service"), service)
                self.assertEqual(inputs.pop("Api"), api)
                self.assertEqual(inputs.pop("PropertySelector"), selector)
                self.assertEqual(inputs.pop("DesiredValues"), [value])
                operation = session.get_service_model(service).operation_model(api)
                validate_parameters(inputs, operation.input_shape)

    def test_original_instance_filters_and_image_tag(self):
        host = self.steps[1]["inputs"]
        self.assertEqual(host["InstanceIds"], [HOST])
        self.assertEqual({f["Name"]: f["Values"] for f in host["Filters"]}, {
            "instance-state-name": ["running"],
            "instance.group-name": ["academy-v1-api-development-sg"],
            "tag:Project": ["academy"],
            "tag:Name": ["academy-v1-api-development"],
            "tag:ManagedBy": ["academy-api-development"],
            "tag:Environment": ["development"],
            "tag:Lifecycle": ["active"],
            "tag:ReleaseId": [RELEASE],
            "tag:VerifiedReleaseId": [RELEASE],
        })
        image = self.steps[2]["inputs"]
        self.assertEqual(image["registryId"], ACCOUNT)
        self.assertEqual(image["repositoryName"], "academy-api")
        self.assertEqual(image["imageIds"], [{"imageTag": RELEASE}])
