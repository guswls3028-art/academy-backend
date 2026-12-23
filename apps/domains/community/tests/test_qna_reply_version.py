"""QnA retry safety, stale drafts and competing staff writers."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from PIL import Image

from apps.core.models import Tenant, TenantMembership
from apps.domains.community.models import PostReply
from apps.domains.community.tests import test_qna_reply_images as fixtures


class ReplyFixture:
    user = fixtures.QnaReplyImageTests.user
    image = fixtures.QnaReplyImageTests.image
    request = fixtures.QnaReplyImageTests.request

    def setUp(self):
        fixtures.QnaReplyImageTests.setUp(self)
        self.other = self.user("qa-admin", "admin")
        self.upload = self.mock("api.views._reply_images.upload_fileobj_to_r2_storage")
        self.mock("services.attachment_urls.r2.generate_presigned_get_url_storage").return_value = (
            "https://example.invalid/image"
        )
        self.notify = self.mock("api.views.post_views.get_reply_event_notifier").return_value
        self.fallback = self.mock("services.qna_notifications.notify_qna_answered")

    def mock(self, path):
        stub = patch("apps.domains.community." + path)
        self.addCleanup(stub.stop)
        return stub.start()

    def send(self, actor=None, *, key="qa-qna-retry-0001", version="0:0", photos=None, content="답변", **extra):
        data = {"content": content, **extra}
        if key is not None:
            data["idempotency_key"] = key
        if version is not None:
            data["expected_reply_version"] = version
        if photos:
            data["files"] = photos
            return self.request("post", "photo_reply", self.photo_path, actor, data)
        return self.request("post", "replies", self.replies_path, actor, data)

    def current_version(self):
        visible = self.request("get", "replies", self.replies_path, self.other).data
        return f"{len(visible)}:{max((row['id'] for row in visible), default=0)}"


class QnaReplyVersionTests(ReplyFixture, TestCase):
    def test_lost_text_response_and_rechecked_followup(self):
        self.notify.return_value = False
        first = self.send()
        self.assertEqual(first.status_code, 201, first.data)
        self.assertNotIn("qna_request_key", first.data)
        self.assertEqual(self.send(content="다른 답변").data["code"], "qna_request_conflict")
        self.assertEqual(self.send(parent_reply=first.data["id"]).status_code, 409)
        self.assertEqual(self.send(photos=[self.image()]).data["code"], "qna_request_conflict")
        conflict = self.send(self.other, photos=[self.image()])
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data["code"], "qna_replies_changed")
        self.upload.assert_not_called()
        self.notify.assert_called_once()
        self.fallback.assert_called_once()

        version = self.current_version()
        followup = self.send(self.other, version=version, photos=[self.image()])
        self.assertEqual(followup.status_code, 201, followup.data)
        replay = self.send(self.other, version=version, photos=[self.image()])
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data["id"], followup.data["id"])
        self.assertEqual(self.send().data["id"], first.data["id"])
        self.assertEqual(self.send(self.other, version=version).data["code"], "qna_request_conflict")
        stream = BytesIO()
        Image.new("RGB", (16, 16), "blue").save(stream, format="PNG")
        changed = SimpleUploadedFile("풀이.png", stream.getvalue(), content_type="image/png")
        for change in ([changed], [self.image("new.png")], [self.image(), self.image("more.png")]):
            self.assertEqual(self.send(self.other, photos=change).data["code"], "qna_request_conflict")
        self.assertEqual(self.post.replies.count(), 2)
        self.upload.assert_called_once()
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.fallback.call_count, 2)
        self.assertEqual([c.kwargs["send_to"] for c in self.notify.call_args_list], ["student", "student"])

    def test_old_photo_namespace_and_legacy_text_stay_supported(self):
        first = self.send(version=None, photos=[self.image()])
        self.assertEqual(first.status_code, 201)
        PostReply.objects.filter(post=self.post, pk=first.data["id"]).update(qna_request_key=None)
        self.assertEqual(self.send(photos=[self.image()]).status_code, 200)
        self.assertEqual(self.send().data["code"], "qna_request_conflict")
        version = self.current_version()
        self.assertEqual(self.send(key=None, version=None).status_code, 201)
        self.assertEqual(self.send(self.other, version=version).data["code"], "qna_replies_changed")
        self.assertEqual(self.notify.call_count, 2)
        self.fallback.assert_not_called()

    def test_deleted_reply_changes_review_and_e2e_notifications_stay_suppressed(self):
        self.post.title = "[E2E] 질문"
        self.post.save(update_fields=["title"])
        first = self.send()
        version = self.current_version()
        removed = self.request(
            "delete", "reply_detail", f"{self.replies_path}{first.data['id']}/", reply_id=first.data["id"],
        )
        self.assertIn(removed.status_code, {200, 204})
        self.assertEqual(self.send(self.other, version=version).data["code"], "qna_replies_changed")
        self.assertEqual(self.current_version(), "0:0")
        self.assertEqual(self.send(self.other).status_code, 201)
        self.assertEqual(self.send(self.other).status_code, 200)
        self.notify.assert_not_called()
        self.fallback.assert_not_called()

    def test_invalid_or_unauthorized_never_returns_an_existing_reply(self):
        for kwargs in ({"key": None}, {"version": "bad"}, {"key": ""}):
            self.assertEqual(self.send(**kwargs).status_code, 400)
        self.assertEqual(self.send().status_code, 201)
        self.assertEqual(self.send(self.student_user).status_code, 403)
        other = Tenant.objects.create(name="QA other", code="qa-other-qna")
        outsider = self.user("qa-other-tenant", "teacher", other)
        self.assertIn(self.send(outsider).status_code, {403, 404})
        TenantMembership.objects.filter(tenant=self.tenant, user=self.staff).update(is_active=False)
        self.assertIn(self.send().status_code, {403, 404})
        self.assertEqual(self.post.replies.count(), 1)
        self.notify.assert_called_once()


class QnaReplyRaceTests(ReplyFixture, TransactionTestCase):
    def test_competing_first_text_and_photo(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        start = Barrier(2, timeout=10)

        def submit(actor, photo):
            try:
                start.wait()
                return self.send(actor, photos=[self.image()] if photo else None)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, self.staff, False), pool.submit(submit, self.other, True)]
            text, photo = [future.result(timeout=15) for future in futures]
        self.assertCountEqual([text.status_code, photo.status_code], [201, 409])
        loser = text if text.status_code == 409 else photo
        self.assertEqual(loser.data["code"], "qna_replies_changed")
        self.assertEqual(self.post.replies.count(), 1)
        self.assertEqual(self.upload.call_count, int(photo.status_code == 201))
        self.notify.assert_called_once()
