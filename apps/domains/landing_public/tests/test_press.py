import io
import os
import uuid
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError

from apps.core.models import Tenant, TenantMembership
from apps.domains.landing_public.api.views.resource_views import PublicResourceReaderView
from apps.domains.landing_public.management.commands.seed_godmin_press_article import ARTICLE_URL, CONTENT, TITLE
from apps.domains.landing_public.models import PublicResourceBoardAccess, PublicResourcePost
from apps.domains.landing_public.tests.test_public_resources import PublicResourceTestBase

URL = "https://news.example.org/story?id=2&ref=web#headline"


def article(**changes):
    return {"category": "press", "title": "기사", "article_url": URL, **changes}


@patch.dict(os.environ, ACADEMY_RUNTIME_ENV="development")
class PublicPressTests(PublicResourceTestBase):
    def test_link_only_article_separate_list_public_reload_and_delete(self):
        report, _ = self.publish()
        for user in (None, self.staff, self.superuser):
            self.assertEqual(self.call("post", "create", article(), user=user).status_code, 403)
        created = self.call("post", "create", article(), user=self.one)
        self.assertEqual(created.status_code, 201, created.data)
        pk = created.data["id"]
        reports = self.call("get", "list").data["results"]
        self.assertEqual([entry["id"] for entry in reports], [report.pk])
        self.assertNotIn("article_url", reports[0])
        self.assertEqual(self.call("get", "list", {"category": "press"}).data["results"], [created.data])
        detail = self.call("get", "retrieve", pk=pk).data
        self.assertEqual((detail["article_url"], detail["content"], detail["files"]), (URL, "", []))
        self.assertEqual(self.call("get", "retrieve", tenant=self.other, pk=pk).status_code, 404)
        self.assertEqual(self.call("delete", "destroy", user=self.two, pk=pk).status_code, 204)
        self.assertEqual(self.call("get", "retrieve", pk=pk).status_code, 404)
        self.assertEqual(self.call("get", "list", {"category": "press"}).data["count"], 0)

    def test_link_required_only_for_press_and_must_be_plain_https(self):
        for value in (
            None, "", "http://news.test", "javascript:alert(1)", "//news.test", "https://",
            "https://a@news.test", "https://a:secret@news.test", "https://@news.test",
            "https://127.0.0.1", "https://localhost", "https://news.test:99999",
            "https://news.test/a b", URL + "\n", " " + URL, URL + "\\", URL + "\x01", URL + "a" * 2048,
        ):
            with self.subTest(url=value):
                response = self.call("post", "create", article(article_url=value, content="본문"), user=self.one)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("article_url", response.data)
        for body in (
            {"category": "press", "title": "기사", "content": "본문", "file_ids": []},
            article(category="analysis", content="본문", file_ids=[]),
        ):
            self.assertEqual(self.call("post", "create", body, user=self.one).status_code, 400)
        self.assertFalse(PublicResourcePost.objects.exists())

    def test_publication_and_edit_replay_include_url_legacy_client_cannot_erase_it(self):
        file = self.file()
        body = article(request_id=str(uuid.uuid4()), content="본문", file_ids=[str(file.pk)])
        first = self.call("post", "create", body, user=self.one).data
        pk = first["id"]
        self.assertEqual(self.call("post", "create", body, user=self.one).data, first)
        changed = article(request_id=body["request_id"], article_url=URL + "2")
        conflict = self.call("post", "create", {**body, **changed}, user=self.one)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data["published_article_url"], URL)
        self.assertEqual(self.call("patch", "partial_update", changed, user=self.two, pk=pk).status_code, 409)
        changed["expected_updated_at"] = first["updated_at"]
        update = self.call("patch", "partial_update", changed, user=self.two, pk=pk)
        self.assertEqual(update.status_code, 200, update.data)
        self.assertEqual(update.data["article_url"], changed["article_url"])
        self.assertEqual(update.data["content"], "본문")
        self.assertEqual(update.data["files"], first["files"])
        self.assertEqual(self.call("patch", "partial_update", changed, user=self.two, pk=pk).data, update.data)
        stale = {**body, "expected_updated_at": first["updated_at"]}
        self.assertEqual(self.call("patch", "partial_update", stale, user=self.one, pk=pk).status_code, 409)
        legacy = self.body(file, expected_updated_at=update.data["updated_at"])
        self.assertEqual(self.call("patch", "partial_update", legacy, user=self.one, pk=pk).status_code, 400)
        self.assertEqual(self.call("get", "retrieve", pk=pk).data, update.data)

    def test_other_tenants_and_production_qa_have_no_press_access_including_files(self):
        file = self.file()
        pk = self.call("post", "create", article(file_ids=[str(file.pk)]), user=self.one).data["id"]
        for code, runtime in (("qa-resources", "production"), ("other", "development"), ("godmin", "production")):
            with self.subTest(code=code), patch.dict(os.environ, ACADEMY_RUNTIME_ENV=runtime):
                self.tenant.code = code  # Even the godmin code cannot substitute for tenant 11.
                self.assertEqual(self.call("get", "list", {"category": "press"}).status_code, 400)
                self.assertEqual(self.call("get", "list").data["count"], 0)
                self.assertEqual(self.call("get", "retrieve", pk=pk).status_code, 404)
                self.assertEqual(self.call("get", file_id=file.pk).status_code, 404)
                req = self.factory.get("/qa/")
                req.tenant = self.tenant
                self.assertEqual(PublicResourceReaderView.as_view()(req, file_id=file.pk).status_code, 404)
                self.assertEqual(self.call("post", "create", article(), user=self.one).status_code, 400)
                self.assertEqual(self.call("delete", "destroy", user=self.two, pk=pk).status_code, 404)


class GodminPressSeedTests(PublicResourceTestBase):
    def configure(self):
        self.tenant = Tenant.objects.create(pk=11, code="godmin", name="godmin", is_active=True)
        for user in (self.one, self.two):
            TenantMembership.ensure_active(tenant=self.tenant, user=user, role="teacher")
        PublicResourceBoardAccess.objects.create(tenant=self.tenant, publisher_one=self.one, publisher_two=self.two)

    def seed(self, user, apply=True):
        output = io.StringIO()
        call_command("seed_godmin_press_article", actor_id=user.pk, apply=apply, stdout=output)
        return output.getvalue()

    def test_exact_target_and_publisher_checks(self):
        self.tenant.code = "godmin"
        self.tenant.save(update_fields=["code"])
        with self.assertRaises(CommandError):
            self.seed(self.one)
        self.tenant.code = "qa-resources"
        self.tenant.save(update_fields=["code"])
        self.configure()
        with self.assertRaises(CommandError):
            self.seed(self.staff)
        TenantMembership.objects.filter(tenant=self.tenant, user=self.two).update(is_active=False)
        with self.assertRaises(CommandError):
            self.seed(self.one)
        self.assertFalse(PublicResourcePost.objects.exists())

    def test_plan_apply_and_rerun_preserve_edited_deleted_and_other_tenant(self):
        foreign = self.publish()[0]
        PublicResourcePost.objects.filter(pk=foreign.pk).update(title=TITLE)
        self.configure()
        self.assertIn("PLAN ONLY", self.seed(self.one, apply=False))
        self.assertFalse(PublicResourcePost.objects.filter(tenant=self.tenant).exists())
        self.assertIn("created id=", self.seed(self.one))
        post = PublicResourcePost.objects.get(tenant=self.tenant)
        self.assertEqual((post.author, post.author_display_name), (self.one, "신과함께"))
        self.assertEqual((post.title, post.content, post.article_url), (TITLE, CONTENT, ARTICLE_URL))
        self.assertEqual(self.call("get", "list", {"category": "press"}).data["results"][0]["id"], post.pk)
        post.title, post.article_url = "수정", URL
        post.save()
        self.assertIn("preserve", self.seed(self.two))
        self.assertEqual(self.call("delete", "destroy", user=self.two, pk=post.pk).status_code, 204)
        self.assertIn("preserve", self.seed(self.one))
        post.refresh_from_db()
        self.assertEqual((post.title, post.article_url, post.status), ("수정", URL, "deleted"))
        self.assertEqual(PublicResourcePost.objects.count(), 2)

    def test_preserve_manual_publications_matching_title_or_url(self):
        self.configure()
        post = self.call("post", "create", article(title=TITLE), user=self.two).data
        self.assertIn("preserve", self.seed(self.one))
        PublicResourcePost.objects.filter(pk=post["id"]).update(title="수정", article_url=ARTICLE_URL)
        self.assertIn("preserve", self.seed(self.one))
        self.assertEqual(PublicResourcePost.objects.count(), 1)
