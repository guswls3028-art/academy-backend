import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

from scripts.v1.jsw_review import identity as review


class FakeSQS:
    def __init__(self):
        self.data = {}
        self.created = []

    def list_queues(self, QueueNamePrefix, MaxResults):
        assert QueueNamePrefix == review.PREFIX
        return {"QueueUrls": list(self.data)}

    def create_queue(self, QueueName, Attributes, tags):
        url = f"https://sqs.{review.REGION}.amazonaws.com/{review.ACCOUNT}/{QueueName}"
        assert url not in self.data
        self.data[url] = (dict(Attributes, QueueArn=f"arn:aws:sqs:{review.REGION}:{review.ACCOUNT}:{QueueName}"), dict(tags))
        self.created.append(QueueName)
        return {"QueueUrl": url}

    def get_queue_url(self, QueueName, QueueOwnerAWSAccountId):
        assert QueueOwnerAWSAccountId == review.ACCOUNT
        for url in self.data:
            if url.rsplit("/", 1)[1] == QueueName:
                return {"QueueUrl": url}
        raise ClientError({"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue"}}, "GetQueueUrl")

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        return {"Attributes": self.data[QueueUrl][0]}

    def list_queue_tags(self, QueueUrl):
        return {"Tags": self.data[QueueUrl][1]}


class ReviewQueuesTests(unittest.TestCase):
    def setUp(self):
        self.sqs = FakeSQS()
        self.addCleanup(patch.stopall)
        patch.object(review.time, "sleep").start()

    def test_real_names_only_and_rerun_preserves_existing_queues(self):
        checked = []
        review.ensure_queues(self.sqs, lambda: checked.append(1))
        self.assertEqual(self.sqs.created, [review.PREFIX + kind for kind in review.VISIBILITY])
        self.assertEqual(len(checked), 4)
        review.ensure_queues(self.sqs, lambda: self.fail("repeated mutation"))
        self.assertEqual(len(self.sqs.created), 4)

    def test_ownership_access_and_encryption_drift_stop_before_other_creates(self):
        for field in ["ManagedBy", "Policy", "RedrivePolicy", "SqsManagedSseEnabled", "VisibilityTimeout"]:
            with self.subTest(field=field):
                sqs = FakeSQS()
                result = sqs.create_queue(QueueName=review.PREFIX + "tools", Attributes=review.attributes("tools"), tags=review.TAGS)
                attrs, tags = sqs.data[result["QueueUrl"]]
                (tags if field == "ManagedBy" else attrs)[field] = "foreign"
                with self.assertRaisesRegex(ValueError, "differs"):
                    review.ensure_queues(sqs, lambda: self.fail("foreign resource mutation"))
                self.assertEqual(len(sqs.created), 1)

    def test_delayed_listing_does_not_repeat_creates(self):
        current = self.sqs.list_queues
        def lagged(**options):
            result = current(**options)
            if len(result["QueueUrls"]) == 4:
                self.sqs.list_queues = current
                result["QueueUrls"].pop()
            return result
        self.sqs.list_queues = lagged
        review.ensure_queues(self.sqs, lambda: None)
        self.assertEqual(len(self.sqs.created), 4)

    def test_foreign_name_and_lock_loss_do_not_write(self):
        self.sqs.data["https://unexpected/" + review.PREFIX + "unknown"] = ({}, {})
        with self.assertRaisesRegex(ValueError, "namespace"):
            review.ensure_queues(self.sqs, lambda: self.fail("unexpected lock check"))
        self.sqs.data.clear()
        def expired():
            raise RuntimeError("lock expired")
        with self.assertRaisesRegex(RuntimeError, "lock expired"):
            review.ensure_queues(self.sqs, expired)
        self.assertEqual(self.sqs.created, [])

    def test_partial_failure_resumes_without_duplicate_queues(self):
        def lose_lock_after_first():
            if self.sqs.created:
                raise RuntimeError("lost")
        with self.assertRaisesRegex(RuntimeError, "lost"):
            review.ensure_queues(self.sqs, lose_lock_after_first)
        self.assertEqual(len(self.sqs.created), 1)
        review.ensure_queues(self.sqs, lambda: None)
        self.assertEqual(len(self.sqs.created), 4)

    def test_execution_and_task_principals_remain_separate(self):
        spec = review.role_specs()
        trust, = spec["trust"]["Statement"]
        self.assertEqual(trust["Principal"], {"Service": "ecs-tasks.amazonaws.com"})
        self.assertEqual(trust["Condition"]["StringEquals"], {"aws:SourceAccount": review.ACCOUNT})
        self.assertEqual(trust["Condition"]["ArnLike"], {"aws:SourceArn": f"arn:aws:ecs:{review.REGION}:{review.ACCOUNT}:*"})
        app, = spec["task"]["Statement"]
        self.assertEqual(set(app["Resource"]), set(review.QUEUES))
        self.assertEqual(set(app["Action"]), {"sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:SendMessage"})
        self.assertEqual(spec["execution"]["Statement"][0]["Resource"], review.PARAMETERS)
        self.assertEqual([row["Action"] for row in spec["execution"]["Statement"] if row["Resource"] == "*"], [["ecr:GetAuthorizationToken"]])
        self.assertFalse(set(a for row in spec["execution"]["Statement"] for a in row["Action"]) & set(app["Action"]))
