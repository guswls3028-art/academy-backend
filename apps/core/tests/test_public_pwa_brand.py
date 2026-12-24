import json

from django.test import RequestFactory, TestCase
from django.utils.cache import has_vary_header
from rest_framework.test import APIRequestFactory

from apps.core.landing.views_manifest import LandingManifestView
from apps.core.models import LandingPage, Program, Tenant, TenantDomain
from apps.core.services.platform_push import build_platform_inbox_payload
from apps.core.views.tenant_info import PublicOgMetaView


class PublicPwaBrandTests(TestCase):
    def _manifest(self, tenant):
        response = self.client.get(
            "/api/v1/core/landing/manifest.json",
            HTTP_HOST="api.hakwonplus.com",
            HTTP_X_TENANT_CODE=tenant.code,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(has_vary_header(response, "X-Tenant-Code"))
        self.assertIn("private", response["Cache-Control"])
        return response.json()

    def test_manifest_uses_selected_academy_without_a_published_brand(self):
        academy = Tenant.objects.create(pk=12, name="정성원영어", code="jeongseongwon-lab")
        platform = Tenant.objects.create(pk=1, name="학원플러스", code="hakwonplus")
        self.assertEqual(self._manifest(platform)["short_name"], platform.name)
        manifest = self._manifest(academy)
        self.assertEqual(manifest["short_name"], academy.name)
        self.assertIn(academy.name, manifest["name"])
        self.assertIn(academy.name, manifest["description"])
        self.assertNotIn("학원플러스", str(manifest))
        self.assertNotIn("hakwonplus", str(manifest))

        page = LandingPage.objects.create(
            tenant=academy, draft_config={"brand_name": "비공개 초안"},
            published_config={"brand_name": "이전 게시본"}, is_published=False,
        )
        self.assertEqual(self._manifest(academy)["short_name"], academy.name)
        page.is_published = True
        for brand in ("", "   "):
            with self.subTest(brand=brand):
                page.published_config = {"brand_name": brand}
                page.save()
                self.assertEqual(self._manifest(academy)["short_name"], academy.name)

    def test_manifest_does_not_assign_platform_brand_by_numeric_id(self):
        academy = Tenant.objects.create(pk=1, name="  ", code="qa-academy")
        manifest = self._manifest(academy)
        self.assertEqual(manifest["short_name"], "우리 학원")
        self.assertNotIn("hakwonplus", str(manifest))

    def test_manifest_preserves_published_academy_overrides(self):
        academy = Tenant.objects.create(name="정성원영어", code="jeongseongwon-lab")
        LandingPage.objects.create(tenant=academy, is_published=True, published_config={
            "brand_name": "  정성원영어 수업  ", "primary_color": "#123456", "logo_url": "/school.png",
        })
        manifest = self._manifest(academy)
        self.assertEqual(manifest["short_name"], "정성원영어 수업")
        self.assertEqual(manifest["theme_color"], "#123456")
        self.assertEqual({icon["src"] for icon in manifest["icons"]}, {"/school.png"})

    def test_platform_install_and_push_use_the_current_brand_assets(self):
        request = RequestFactory().get("/api/v1/core/landing/manifest.json")
        request.tenant = Tenant.objects.create(name="학원플러스", code="hakwonplus")
        manifest = json.loads(LandingManifestView.as_view()(request).content)
        icons = {icon["sizes"]: icon["src"] for icon in manifest["icons"]}
        push = build_platform_inbox_payload(kind="bug", count=1)
        root = "/tenants/hakwonplus"
        version = "?v=20261119"
        self.assertEqual(icons, {
            f"{size}x{size}": f"https://hakwonplus.com{root}/pwa-{size}.png{version}"
            for size in (192, 512)
        })
        self.assertEqual(push["icon"], f"{root}/pwa-192.png{version}")
        self.assertEqual(push["badge"], f"{root}/apple-touch-icon.png{version}")

    def test_platform_crawler_metadata_resolves_icons_and_preserves_uploaded_art(self):
        tenant = Tenant.objects.create(name="학원플러스", code="hakwonplus")
        TenantDomain.objects.filter(tenant=tenant).update(host="hakwonplus.com", is_active=True)
        request = APIRequestFactory().get("/api/v1/core/og-meta/", {"hostname": "hakwonplus.com"})
        meta = PublicOgMetaView.as_view()(request).data
        for key, filename in {
            "image": "og-image", "favicon": "favicon", "pwa_icon_192": "pwa-192",
            "pwa_icon_512": "pwa-512", "apple_touch_icon": "apple-touch-icon",
        }.items():
            self.assertEqual(meta[key], f"/tenants/hakwonplus/{filename}.png?v=20261119")
        tenant.og_image_url = "https://cdn.example/custom-share.png"
        tenant.save(update_fields=["og_image_url"])
        self.assertEqual(PublicOgMetaView.as_view()(request).data["image"], tenant.og_image_url)

    def test_custom_tenant_exposes_its_uploaded_logo_for_pwa_install(self):
        tenant = Tenant.objects.create(
            name="새봄학원",
            code="new_academy",
            is_active=True,
        )
        TenantDomain.objects.filter(tenant=tenant).update(
            host="new-academy.example",
            is_active=True,
        )
        Program.objects.filter(tenant=tenant).update(
            ui_config={
                "logo_url": "https://cdn.example.com/tenant/new/logo.png",
                "window_title": "새봄학원",
            },
        )
        request = APIRequestFactory().get(
            "/api/v1/core/og-meta/",
            {"hostname": "new-academy.example"},
        )

        response = PublicOgMetaView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "새봄학원")
        self.assertEqual(response.data["tenant_code"], tenant.code)
        self.assertEqual(
            response.data["apple_touch_icon"],
            "https://cdn.example.com/tenant/new/logo.png",
        )
        self.assertNotIn("hakwonplus", str(response.data).lower())

        tenant.is_active = False
        tenant.save(update_fields=["is_active"])
        inactive = PublicOgMetaView.as_view()(request)
        self.assertEqual(inactive.data["title"], "")
        self.assertNotIn("tenant_code", inactive.data)
