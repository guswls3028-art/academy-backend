"""Q&A recovery exercises the same private lists and write permissions as the live API."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.urls import resolve
from rest_framework.test import force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.community.models import PostEntity, PostReply, QnaTrashEntry
from apps.domains.community.tests.test_qna_reply_version import ReplyFixture


class TrashFixture(ReplyFixture):
    path = "/api/v1/community/posts/qna-trash/"

    def api(self, url, user=None, tenant=None, method="get"):
        match = resolve(url.split("?")[0])
        request = getattr(self.factory, method)(url)
        force_authenticate(request, user or self.staff)
        request.tenant = tenant or self.tenant
        return match.func(request, **match.kwargs)

    def restore(self, pk, user=None, tenant=None):
        return self.api(f"{self.path}{pk}/restore/", user, tenant, method="post")

    def delete(self, reply=None, user=None, version=None):
        url = f"/api/v1/community/posts/{self.post.pk}/"
        if reply:
            url += f"replies/{reply}/"
        if version is not None:
            url += "?expected_reply_version=" + version
        return self.api(url, user, method="delete")

    def items(self, user=None, tenant=None):
        result = self.api(self.path, user, tenant)
        self.assertEqual(result.status_code, 200, result.data)
        return result.data["results"]


class TrashTests(TrashFixture, TestCase):
    def test_question_original_identity_pending_and_lost_restore_response(self):
        original = self.post
        self.assertEqual(self.delete(version="ids:").status_code, 204)
        self.assertEqual(self.delete().status_code, 404)
        self.assertEqual(self.items(self.student_user), [])
        [entry] = self.items(self.other)
        self.assertEqual(entry["post_id"], original.pk)
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["preview"], original.content)
        detail = f"/api/v1/community/posts/{original.pk}/"
        pending = "/api/v1/community/admin/posts/?post_type=qna&qna_filter=pending"
        self.assertEqual(self.api(pending).data["count"], 0)
        for user in (self.student_user, self.staff):
            self.assertEqual(self.api(detail, user).status_code, 404)
            self.assertEqual(self.api(self.replies_path, user).status_code, 404)
        self.assertEqual(self.restore(entry["id"], self.student_user).status_code, 404)
        self.assertEqual(self.restore(entry["id"], self.other).data, {"post_id": original.pk, "reply_id": None})
        self.assertEqual(self.restore(entry["id"]).status_code, 200)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.api(pending).data["count"], 1)
        for user in (self.student_user, self.staff):
            self.assertEqual(self.api(detail, user).data["content"], original.content)
        self.assertEqual(PostEntity.objects.get(pk=original.pk).created_at, original.created_at)
        self.assertEqual(self.delete().status_code, 204)
        self.assertEqual(self.restore(entry["id"]).status_code, 409)
        self.assertNotEqual(self.items()[0]["id"], entry["id"])
        self.notify.assert_not_called()

    def test_nested_earlier_deletions_stay_deleted_and_retry_does_not_resend(self):
        answer = self.send().data["id"]
        self.assertEqual(self.delete(version="ids:").status_code, 409)
        child = self.send(key="child-reply-00001", version=self.current_version(), parent_reply=answer).data["id"]
        self.assertEqual(self.delete(child).status_code, 204)
        [child_batch] = self.items()
        self.assertEqual(self.delete(answer).status_code, 204)
        [answer_batch] = self.items()
        self.assertEqual(self.restore(child_batch["id"]).status_code, 409)
        self.assertEqual(self.send().data["code"], "qna_reply_trashed")
        self.assertEqual(self.delete().status_code, 204)
        [question] = self.items()
        self.assertEqual(question["reply_count"], 0)
        self.assertEqual(self.restore(answer_batch["id"]).status_code, 409)
        self.assertEqual(self.restore(question["id"]).status_code, 200)
        self.assertEqual(self.current_version(), "0:0")
        self.assertEqual(self.restore(answer_batch["id"]).data["reply_id"], answer)
        self.assertEqual(self.current_version(), f"1:{answer}")
        self.assertEqual(self.send().data["id"], answer)
        self.assertEqual(self.restore(child_batch["id"]).status_code, 200)
        self.assertEqual(self.current_version(), f"2:{child}")
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.delete(answer).status_code, 204)
        [tree] = self.items()
        self.assertEqual(tree["reply_count"], 1)
        self.assertEqual(self.current_version(), "0:0")
        self.assertEqual(self.restore(tree["id"]).status_code, 200)
        self.assertEqual(self.current_version(), f"2:{child}")

    def test_swapped_answer_with_same_count_and_latest_id_blocks_stale_delete(self):
        first = self.send().data["id"]
        second = self.send(key="qa-second-reply-01", version=self.current_version()).data["id"]
        third = self.send(key="qa-third-reply-001", version=self.current_version()).data["id"]
        self.assertEqual(self.delete(first).status_code, 204)
        [entry] = self.items()
        self.assertEqual(self.delete(second).status_code, 204)
        self.assertEqual(self.restore(entry["id"]).status_code, 200)
        self.assertEqual(self.delete(version=f"ids:{second},{third}").status_code, 409)
        self.assertEqual(self.delete(version=f"ids:{first},{third}").status_code, 204)
        self.assertEqual(self.items()[0]["reply_count"], 2)

    def test_self_deletion_other_students_tenants_and_role_changes(self):
        other_tenant = Tenant.objects.create(name="Other", code="qa-trash-other")
        outsider = self.user("qa-trash-outsider", "teacher", other_tenant)
        stranger = self.user("qa-peer", "student")
        type(self.student).objects.create(tenant=self.tenant, user=stranger, name="동료", ps_number="S03")
        self.assertEqual(self.delete(user=stranger).status_code, 404)
        self.assertEqual(self.delete(user=self.student_user).status_code, 204)
        [item] = self.items(self.student_user)
        for user, tenant in [(stranger, self.tenant), (self.staff, self.tenant), (outsider, other_tenant)]:
            self.assertEqual(self.items(user, tenant), [])
            self.assertEqual(self.restore(item["id"], user, tenant).status_code, 404)
        self.assertEqual(self.restore(item["id"], self.student_user).status_code, 200)
        self.assertEqual(self.delete().status_code, 204)
        [item] = self.items()
        self.assertEqual(self.items(outsider, other_tenant), [])
        self.assertEqual(self.restore(item["id"], outsider, other_tenant).status_code, 404)
        TenantMembership.objects.filter(user=self.staff, tenant=self.tenant).update(is_active=False)
        self.assertEqual(self.restore(item["id"]).status_code, 403)
        self.assertEqual(self.restore(item["id"], self.other).status_code, 200)

    def test_rollback_recovery_and_tenant_cleanup(self):
        self.send()
        self.assertEqual(self.delete().status_code, 204)
        [entry] = self.items()
        with patch.object(QnaTrashEntry, "save", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                self.restore(entry["id"])
        self.assertFalse(PostEntity.objects.filter(tenant=self.tenant).exists())
        self.assertFalse(PostReply.objects.filter(tenant=self.tenant).exists())
        self.assertEqual(self.items()[0]["id"], entry["id"])
        self.assertEqual(self.restore(entry["id"]).status_code, 200)
        self.assertEqual(self.delete().status_code, 204)
        self.tenant.delete()
        self.assertFalse(QnaTrashEntry.objects.exists())


class TrashConcurrencyTests(TrashFixture, TransactionTestCase):
    def test_delete_vs_new_answer(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        start = Barrier(2, timeout=10)

        def race(operation):
            try:
                start.wait()
                return operation().status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(race, lambda: self.delete(version="ids:")),
                pool.submit(race, lambda: self.send(self.other)),
            ]
            statuses = [future.result(timeout=15) for future in futures]
        self.assertIn(statuses, [[204, 404], [409, 201]])
        self.assertEqual(len(self.items()), int(statuses[0] == 204))
        self.assertEqual(PostReply.objects.filter(post=self.post).count(), int(statuses[1] == 201))
