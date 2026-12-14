from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.core.landing.views_config import LandingPublicView
from apps.core.models import LandingPage
from apps.domains.community.api.views.admin_views import AdminPostViewSet
from apps.domains.community.api.views.post_views import PostViewSet
from apps.domains.community.models import PostEntity, PostMapping, PostReply
from apps.domains.community.tests.test_p0_community_hardening import CommunityHardeningFixture, Student


class TestQuestionTotals(CommunityHardeningFixture):
    def setUp(self):
        super().setUp()
        self.tenant.code = "tchul"
        self.tenant.save(update_fields=["code"])
        self.landing = LandingPage.objects.create(
            tenant=self.tenant, is_published=True, published_config={"brand_name": "Test"},
        )

    def _public(self, tenant):
        request = self.factory.get("/api/v1/core/landing/public/?tenant=tchul&q=private")
        request.tenant = tenant
        return LandingPublicView.as_view()(request)

    def _admin(self, user=None, **params):
        request = self._request(
            "get", user or self.owner, "/api/v1/community/admin/posts/",
            {"post_type": "qna", "page_size": 100, **params},
        )
        return AdminPostViewSet.as_view({"get": "list"})(request)

    def _question(self, **overrides):
        fields = dict(
            tenant=self.tenant, post_type="qna", title="private", author_role="student",
            created_by=self.student,
        )
        return PostEntity(**{**fields, **overrides})

    @patch("apps.domains.community.services.qna_notifications.notify_qna_created")
    def test_student_submission_changes_only_anonymous_total_and_staff_queue(self, notify):
        before = self._public(self.tenant).data
        self.assertEqual(before["qna_total"], 0)
        request = self._request("post", self.student_user, "/api/v1/community/posts/", {
            "post_type": "qna", "title": "private", "content": "My question", "node_ids": [],
        })
        created = PostViewSet.as_view({"post": "create"})(request)
        self.assertEqual(created.status_code, 201)
        notify.assert_called_once()
        self.assertEqual(self._public(self.tenant).data, {**before, "qna_total": 1})
        item = self._admin(qna_filter="pending").data["results"][0]
        self.assertEqual(item["id"], created.data["id"])
        PostReply.objects.create(tenant=self.tenant, post_id=item["id"], content="Reply")
        self.assertEqual(self._admin(qna_filter="pending").data["count"], 0)
        self.assertEqual(self._public(self.tenant).data, {**before, "qna_total": 1})
        self.landing.refresh_from_db()
        self.assertEqual(self.landing.published_config, {"brand_name": "Test"})

    def test_public_total_includes_history_and_only_published_local_student_questions(self):
        now = timezone.now()
        past = now - timedelta(days=365)
        history = PostEntity.objects.bulk_create([self._question(published_at=past) for _ in range(101)])
        PostEntity.objects.filter(pk__in=[p.pk for p in history]).update(created_at=past)
        PostEntity.objects.bulk_create([
            self._question(tenant=self.other_tenant),
            self._question(created_by=None),
            self._question(author_role="staff"),
            self._question(author_role="parent"),
            self._question(status="archived"),
            self._question(status="draft"),
            self._question(published_at=now + timedelta(days=1)),
            self._question(support_kind="bug"),
            self._question(post_type="counsel"),
        ])
        self.assertEqual(self._public(self.tenant).data["qna_total"], 101)
        Student.objects.filter(pk=self.student.pk).update(deleted_at=now)
        self.assertEqual(self._public(self.tenant).data["qna_total"], 0)
        Student.objects.filter(pk=self.student.pk).update(deleted_at=None, tenant=self.other_tenant)
        self.assertEqual(self._public(self.tenant).data["qna_total"], 0)
        self.assertEqual(self._admin(qna_filter="all").data["count"], 1)  # Existing null-author row.

    @patch("apps.domains.community.selectors.post_selector.count_published_student_questions",
           side_effect=DatabaseError)
    def test_other_tenants_unpublished_and_unavailable_metric(self, count):
        LandingPage.objects.create(
            tenant=self.other_tenant, is_published=True, published_config={"brand_name": "Other"},
        )
        self.assertNotIn("qna_total", self._public(self.other_tenant).data)
        self.assertIn(self._public(None).status_code, (401, 403))
        self.landing.unpublish()
        self.assertEqual(self._public(self.tenant).data, {"has_landing": False})
        count.assert_not_called()
        self.landing.is_published = True
        self.landing.save(update_fields=["is_published"])
        result = self._public(self.tenant)
        self.assertTrue(result.data["has_landing"])
        self.assertNotIn("qna_total", result.data)
        count.assert_called_once_with(self.tenant)

    def test_admin_pages_and_filters_use_full_visible_queue(self):
        rows = PostEntity.objects.bulk_create([
            self._question(title="Oldest"), self._question(status="draft", author_role="staff"),
            *[self._question() for _ in range(99)],
        ])
        PostEntity.objects.bulk_create([self._question(support_kind="feedback"), self._question(tenant=self.other_tenant)])
        PostReply.objects.bulk_create([
            PostReply(tenant=self.tenant, post=rows[0], content="First"),
            PostReply(tenant=self.tenant, post=rows[0], content="Second"),
            PostReply(tenant=self.other_tenant, post=rows[1], content="Foreign"),
        ])
        counts = {"all": 101, "pending": 100, "resolved": 1}
        with CaptureQueriesContext(connection) as queries:
            first = self._admin(qna_filter="all")
        self.assertLessEqual(len(queries), 9)
        self.assertEqual(first.data["count"], 101)
        self.assertEqual(first.data["qna_counts"], counts)
        self.assertEqual(len(first.data["results"]), 100)
        self.assertNotIn(rows[0].id, [p["id"] for p in first.data["results"]])
        second = self._admin(qna_filter="all", page=2)
        self.assertEqual([p["id"] for p in second.data["results"]], [rows[0].id])
        self.assertEqual(self._admin(qna_filter="pending").data["count"], 100)
        resolved = self._admin(self.teacher, qna_filter="resolved")
        self.assertEqual(resolved.data["count"], 1)
        self.assertEqual(resolved.data["results"][0]["replies_count"], 2)
        for status, expected in [("pending", 0), ("resolved", 1), ("all", 1)]:
            result = self._admin(qna_filter=status, q="Oldest")
            self.assertEqual(result.data["count"], expected)
            self.assertEqual(result.data["qna_counts"], counts)

    def test_opt_in_search_scopes_student_lecture_and_status(self):
        post = self._question()
        post.save()
        for node in [self.visible_node, self.hidden_node, self.foreign_node]:
            PostMapping.objects.create(post=post, node=node)
        for text in ["Student", "Visible", "Lecture"]:
            self.assertEqual(self._admin(qna_filter="all", q=text).data["count"], 1)
        self.assertEqual(self._admin(qna_filter="all", q="Foreign").data["count"], 0)
        self.assertEqual(self._admin(q="Student").data, {"count": 0, "results": []})
        self.assertEqual(self._admin(qna_filter="unknown").status_code, 400)
        self.assertEqual(self._admin(qna_filter="all", post_type="board").status_code, 400)
        self.assertEqual(self._admin(self.student_user, qna_filter="all").status_code, 403)
