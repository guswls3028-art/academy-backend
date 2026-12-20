from copy import deepcopy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.landing.config_helpers import default_draft_config
from apps.core.landing.views_config import (
    LandingAdminView,
    LandingPublicView,
    LandingPublishView,
    LandingUnpublishView,
    LandingUploadImageView,
)
from apps.core.landing.views_hit_report import toggle_hit_report_on_landing
from apps.core.models import LandingPage, Tenant, TenantMembership


class LandingStudioTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(
            name="Studio Academy", code="studio-test", phone="02-1234-5678", address="Private address",
        )
        self.owner = get_user_model().objects.create_user(
            username="studio-owner", tenant=self.tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.owner, role="admin")
        self.draft = default_draft_config(self.tenant)
        self.draft["studio"] = {"layout": "portrait", "menu": [{"key": "about", "label": "강사 소개"}]}
        self.upload = self.enterContext(patch("apps.infrastructure.storage.r2.upload_fileobj_to_r2_admin"))
        self.sign = self.enterContext(patch(
            "apps.infrastructure.storage.r2.generate_presigned_get_url_admin",
            side_effect=lambda key, expires_in: f"https://test.r2.example.com/test-admin/{key}?sig=new",
        ))

    def request(self, view, method="get", **data):
        multipart = view == LandingUploadImageView
        req = getattr(self.factory, method)("/", data, format="multipart" if multipart else "json")
        req.tenant = self.tenant
        if view != LandingPublicView:
            force_authenticate(req, user=self.owner)
        return view.as_view()(req)

    def asset(self, field="asset", **kwargs):
        image = SimpleUploadedFile("photo.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        response = self.request(LandingUploadImageView, "post", file=image, field=field, **kwargs)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def save(self, draft, **kwargs):
        response = self.request(LandingAdminView, "put", draft_config=draft, **kwargs)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def page(self):
        return LandingPage.objects.get(tenant=self.tenant)

    def test_studio_assets_are_durable_across_preview_round_trip_and_publish(self):
        photo = self.asset()
        self.assertFalse(LandingPage.objects.filter(tenant=self.tenant).exists())
        self.assertEqual(self.upload.call_args.kwargs["key"], photo["key"])
        old = f"https://test-admin.test.r2.example.com/{photo['key']}?expired=1"
        self.draft.update(logo_url=photo["key"], hero_image_url=old, hero_images=["", photo["url"]])
        self.draft["sections"].extend([
            {"type": "instructor_profile", "enabled": True, "items": [{"photo_url": old}]},
            {"type": "hero_carousel", "enabled": True, "items": [{"image_url": photo["url"]}]},
        ])
        first = self.save(self.draft, expected_updated_at=None)
        self.assertEqual(self.request(LandingPublicView).data, {"has_landing": False})
        second = self.save(first["draft_config"], expected_updated_at=first["updated_at"])
        saved = self.page().draft_config
        self.assertNotIn("?sig=", str(saved))
        self.assertNotIn("?expired=", str(saved))
        self.assertEqual(saved["hero_images"], ["", photo["key"]])
        self.assertEqual(saved["studio"], self.draft["studio"])
        self.assertEqual(self.request(
            LandingPublishView, "post", expected_updated_at=second["updated_at"],
        ).status_code, 200)
        self.assertEqual(self.page().published_config["logo_url"], photo["key"])
        public = self.request(LandingPublicView).data["config"]
        self.assertEqual(public["hero_image_url"], photo["url"])
        self.assertEqual(public["hero_images"], ["", photo["url"]])
        sections = {section["type"]: section for section in public["sections"]}
        self.assertEqual(sections["hero_carousel"]["items"][0]["image_url"], photo["url"])
        self.assertEqual(sections["instructor_profile"]["items"][0]["photo_url"], photo["url"])
        admin = self.request(LandingAdminView).data["published_config"]
        self.assertEqual(admin["hero_images"], public["hero_images"])
        self.assertEqual(admin["studio"], public["studio"])

    def test_legacy_uploads_create_new_versions_without_overwriting_published_media(self):
        original = self.asset("hero_slot", slot=2)
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
        prior = self.page()
        self.asset()
        self.assertEqual(self.page().updated_at, prior.updated_at)
        replacement = self.asset("hero_slot", slot=2)
        self.assertNotEqual(original["key"], replacement["key"])
        self.assertEqual(self.page().draft_config["hero_images"], ["", "", replacement["key"]])
        self.assertEqual(self.request(LandingPublicView).data["config"]["hero_images"][2], original["url"])
        self.assertEqual(self.page().published_config, prior.published_config)

    def test_legacy_url_normalization_preserves_external_and_static_images(self):
        key = f"landing/{self.tenant.id}/hero_5.jpeg"
        self.draft.update(
            hero_images=[f"https://test.r2.example.com/test-admin/{key}?expired=1", "/img/local.png"],
            logo_url="https://example.org/logo.webp",
        )
        LandingPage.objects.create(tenant=self.tenant, draft_config=self.draft)
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
        page = self.page()
        self.assertEqual(page.draft_config["hero_images"], [key, "/img/local.png"])
        self.assertEqual(page.published_config["logo_url"], self.draft["logo_url"])
        self.assertIn("?sig=new", self.request(LandingPublicView).data["config"]["hero_images"][0])

    def test_foreign_or_unrecognized_storage_references_never_get_signed(self):
        foreign = f"landing/{self.tenant.id + 1}/hero.png"
        for value in (
            foreign,
            f"https://test.r2.example.com/test-admin/{foreign}?expired=1",
            f"https://test-admin.test.r2.example.com/{foreign}",
            f"landing/{self.tenant.id}/../other/hero.png",
            f"landing/{self.tenant.id}/other.png",
            "javascript:alert(1)",
        ):
            with self.subTest(value=value):
                draft = deepcopy(self.draft)
                draft["sections"].append({"type": "hero_carousel", "items": [{"image_url": value}]})
                self.assertEqual(self.request(LandingAdminView, "put", draft_config=draft).status_code, 400)
        self.assertFalse(LandingPage.objects.filter(tenant=self.tenant).exists())
        self.draft.update(logo_url=foreign, hero_images=[foreign])
        LandingPage.objects.create(
            tenant=self.tenant, draft_config=self.draft, published_config=self.draft, is_published=True,
        )
        self.assertEqual(self.request(LandingPublicView).data["config"]["hero_images"], [""])
        self.assertEqual(self.request(LandingAdminView).data["draft_config"]["logo_url"], "")
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 400)
        self.sign.assert_not_called()

    def test_stale_writes_are_rejected_and_legacy_public_template_is_pinned(self):
        original = LandingPage.objects.create(
            tenant=self.tenant, draft_config=self.draft, published_config={"brand_name": "Public"},
            template_key="academic_trust", is_published=True,
        )
        stamp = original.updated_at.isoformat()
        fresh = self.save(self.draft, expected_updated_at=stamp, template_key="premium_dark")
        self.assertEqual(self.request(LandingPublicView).data["template_key"], "academic_trust")
        for expected in (None, stamp):
            response = self.request(
                LandingAdminView, "put", draft_config={"brand_name": "Stale"}, expected_updated_at=expected,
            )
            self.assertEqual(response.status_code, 409)
        response = self.request(LandingPublishView, "post", expected_updated_at=stamp)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.page().draft_config["brand_name"], self.draft["brand_name"])
        self.assertEqual(self.page().published_config["brand_name"], "Public")
        published = self.request(LandingPublishView, "post", expected_updated_at=fresh["updated_at"])
        self.assertEqual(published.status_code, 200)
        self.assertEqual(self.request(LandingPublicView).data["template_key"], "premium_dark")
        stale = self.request(LandingUnpublishView, "post", expected_updated_at=fresh["updated_at"])
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(self.page().is_published)
        stopped = self.request(LandingUnpublishView, "post", expected_updated_at=published.data["updated_at"])
        self.assertNotEqual(stopped.data["updated_at"], published.data["updated_at"])
        self.assertFalse(self.request(LandingPublicView).data["has_landing"])

    def test_failed_save_or_blank_brand_publish_keeps_previous_snapshot(self):
        first = self.save(self.draft)
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
        for draft in ({"sections": ["bad"]}, {"sections": [{"type": "hero", "items": 1}]}):
            self.assertEqual(self.request(LandingAdminView, "put", draft_config=draft).status_code, 400)
        self.assertEqual(self.page().draft_config, first["draft_config"])
        self.save({"brand_name": "   "})
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 400)
        self.assertEqual(self.page().published_config["brand_name"], self.draft["brand_name"])

    def toggle_report(self, action="add"):
        with (
            patch("apps.domains.matchup.models.MatchupHitReport.objects.filter") as reports,
            patch("apps.core.landing.views_hit_report.prewarm_hit_report_previews_for_landing") as warm,
            patch("apps.core.landing.views_hit_report.verify_prepared_hit_report_previews"),
        ):
            reports.return_value.exists.return_value = True
            toggle_hit_report_on_landing(self.tenant, 12, action)
            self.assertEqual(warm.call_args.args[1], self.page().published_config)

    def test_report_toggle_only_changes_target_report_in_existing_public_snapshot(self):
        published = {
            "brand_name": "Original",
            "template_key": "academic_trust",
            "sections": [{
                "type": "hit_reports", "enabled": True, "order": 0, "items": [{"report_id": 5}],
            }],
        }
        LandingPage.objects.create(
            tenant=self.tenant, template_key="premium_dark", draft_config=self.draft,
            published_config=published, is_published=True,
        )
        self.toggle_report()
        expected = deepcopy(published)
        expected["sections"][0]["items"].append({"report_id": 12})
        self.assertEqual(self.page().published_config, expected)
        self.assertEqual(self.page().draft_config["studio"], self.draft["studio"])
        self.toggle_report("remove")
        self.assertEqual(self.page().published_config, published)

    def test_first_report_does_not_publish_private_contacts_or_pending_design(self):
        self.draft.update(brand_name="Private draft", logo_url="https://example.org/new.png")
        self.save(self.draft, template_key="premium_dark")
        self.toggle_report()
        public = self.request(LandingPublicView).data["config"]
        self.assertEqual(public["brand_name"], self.tenant.name)
        self.assertEqual(public["template_key"], "minimal_tutor")
        self.assertNotIn("studio", public)
        self.assertNotIn(self.tenant.address, str(public))
        self.assertNotIn(self.tenant.phone, str(public))
        self.assertNotIn(self.draft["logo_url"], str(public))
        self.assertEqual(self.page().draft_config["brand_name"], "Private draft")

    def test_template_only_edit_during_publish_is_rejected(self):
        saved = self.save(self.draft)

        def edit_template(*args):
            LandingPage.objects.filter(tenant=self.tenant).update(template_key="academic_trust")
            return {}

        with patch(
            "apps.core.landing.views_hit_report.prewarm_hit_report_previews_for_landing",
            side_effect=edit_template,
        ):
            response = self.request(LandingPublishView, "post", expected_updated_at=saved["updated_at"])
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.page().is_published)

    def test_upload_permissions_and_malformed_photo_fail_before_writing_storage(self):
        file = SimpleUploadedFile("invalid.png", b"<html>", content_type="image/png")
        response = self.request(LandingUploadImageView, "post", file=file, field="asset")
        self.assertEqual(response.status_code, 400)
        TenantMembership.objects.filter(tenant=self.tenant, user=self.owner).update(role="teacher")
        response = self.request(LandingUploadImageView, "post", field="asset")
        self.assertEqual(response.status_code, 403)
        self.upload.assert_not_called()
        self.assertFalse(LandingPage.objects.filter(tenant=self.tenant).exists())

    def test_draft_only_report_preserves_expiry_when_explicitly_published(self):
        section = next(s for s in self.draft["sections"] if s["type"] == "hit_reports")
        section.update(enabled=True, items=[{"report_id": 12, "published_until": "2024-01-01"}])
        LandingPage.objects.create(
            tenant=self.tenant, draft_config=self.draft, is_published=True,
            published_config={"brand_name": "Public", "sections": []},
        )
        self.toggle_report()
        public = self.page().published_config
        self.assertEqual(public["sections"][0]["items"], section["items"])

    def test_first_report_already_in_draft_publishes_only_requested_id_and_deadline(self):
        section = next(s for s in self.draft["sections"] if s["type"] == "hit_reports")
        selected = {"report_id": 12, "published_until": "2030-01-01"}
        section.update(enabled=True, items=[{"report_id": 7}, selected])
        self.save(self.draft)
        self.toggle_report()
        page = self.page()
        self.assertTrue(page.is_published)
        public = next(s for s in page.published_config["sections"] if s["type"] == "hit_reports")
        self.assertTrue(public["enabled"])
        self.assertEqual(public["items"], [selected])
        draft = next(s for s in page.draft_config["sections"] if s["type"] == "hit_reports")
        self.assertEqual(draft["items"], section["items"])

    def test_hidden_sections_and_popup_are_removed_before_signing_only_for_visitors(self):
        key = f"landing/{self.tenant.id}/hero.png"
        self.draft.update(
            tagline="Shared heading", subtitle="Shared subtitle", hero_image_url=key, hero_images=[key],
            hero_primary_cta={"link": "/hidden-action"}, cta_link="/hidden-action",
            notice_popup={"enabled": False, "title": "Hidden popup", "link": "/hidden-link"},
            sections=[
                {"type": "hero", "enabled": False, "order": 1, "hero_primary_cta": {"link": "/hidden-action"}},
                {"type": "contact", "enabled": False, "order": 2},
                {"type": "instructor_profile", "enabled": False, "order": 3, "items": [{"photo_url": key}]},
                {"type": "hero_carousel", "enabled": False, "order": 4, "items": [{"image_url": key}]},
                {"type": "about", "enabled": False, "order": 5, "description": "Hidden article"},
                {"type": "hit_reports", "enabled": False, "order": 6, "items": [{"report_id": 42}]},
                {"type": "features", "enabled": True, "order": 7, "title": "Visible"},
            ],
        )
        self.save(self.draft)
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
        snapshot = self.page().published_config
        self.sign.reset_mock()
        public = self.request(LandingPublicView).data["config"]
        self.sign.assert_not_called()
        for section in public["sections"]:
            if not section["enabled"]:
                self.assertEqual(set(section), {"type", "enabled", "order"})
        for hidden in (
            "report_id", "Hidden", "/hidden", "hero_primary_cta", self.tenant.phone, self.tenant.address, key,
        ):
            self.assertNotIn(hidden, str(public))
        self.assertEqual(public["notice_popup"], {"enabled": False})
        self.assertIn("Visible", str(public))
        self.assertEqual(public["tagline"], "Shared heading")
        self.assertEqual(public["subtitle"], "Shared subtitle")
        self.assertEqual(self.page().published_config, snapshot)
        admin = self.request(LandingAdminView).data
        for saved in (admin["draft_config"], admin["published_config"]):
            self.assertIn("Hidden popup", str(saved))
            self.assertIn("Hidden article", str(saved))
            self.assertIn("?sig=new", str(saved))
            self.assertIn("report_id", str(saved))
        restored = admin["draft_config"]
        for section in restored["sections"]:
            if section["type"] in ("hero", "contact", "hero_carousel", "instructor_profile", "about"):
                section["enabled"] = True
        restored["notice_popup"]["enabled"] = True
        self.save(restored)
        self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
        reopened = self.request(LandingPublicView).data["config"]
        self.assertIn("?sig=new", str(reopened))
        self.assertIn("Hidden article", str(reopened))
        self.assertIn("Hidden popup", str(reopened))
        self.assertEqual(reopened["contact"]["phone"], self.tenant.phone)

    def test_popup_expiry_and_legacy_global_fields(self):
        self.draft.pop("studio")
        self.draft["hero_image_url"] = f"landing/{self.tenant.id}/hero.png"
        for section in self.draft["sections"]:
            section["enabled"] = False
        for expiry, active in [("2020-01-01T00:00:00Z", False), ("bad", False), ("2099-01-01T00:00:00Z", True)]:
            with self.subTest(expiry=expiry):
                self.draft["notice_popup"] = {
                    "enabled": True, "expire_at": expiry, "content": "Popup body", "link": "/notice",
                }
                self.save(self.draft, template_key="premium_dark")
                self.assertEqual(self.request(LandingPublishView, "post").status_code, 200)
                public = self.request(LandingPublicView).data["config"]
                self.assertEqual(public["notice_popup"], self.draft["notice_popup"] if active else {"enabled": False})
                self.assertEqual(public["contact"], self.draft["contact"])
                self.assertIn("?sig=new", public["hero_image_url"])

    def test_only_enabled_report_registration_reaches_landing_and_sitemap(self):
        from apps.core.landing.views_sitemap import LandingSitemapView
        from apps.domains.landing_public.services.matchup_guard import get_published_hit_report_ids
        from apps.domains.matchup.views_hit_report import _is_report_in_published_landing

        page = LandingPage.objects.create(tenant=self.tenant, is_published=True)
        for enabled in (False, True):
            section = {"type": "hit_reports", "enabled": enabled, "order": 0, "items": [{"report_id": 12}]}
            page.published_config = {"brand_name": "Studio", "sections": [section]}
            page.save()
            public = self.request(LandingPublicView).data["config"]
            self.assertEqual("report_id" in str(public), enabled)
            sitemap = self.request(LandingSitemapView)
            self.assertEqual(b"/landing/reports/12" in sitemap.content, enabled)
            self.assertEqual(12 in get_published_hit_report_ids(self.tenant), enabled)
            self.assertEqual(_is_report_in_published_landing(self.tenant, 12), enabled)
