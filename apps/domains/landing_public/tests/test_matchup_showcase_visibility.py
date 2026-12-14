from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.landing_public.api.views.exam_showcase_views import PublicExamShowcaseViewSet
from apps.domains.landing_public.api.views.matchup_showcase_views import (
    PublicMatchupShowcaseViewSet,
    _matchup_upload_snapshot_key,
)
from apps.domains.landing_public.models import PublicExamShowcase, PublicMatchupShowcase
from apps.support.landing_public.matchup_showcase_dependencies import (
    _snapshot_meta_from_report,
    matchup_generated_snapshot_key,
)

User = get_user_model()


def test_showcase_snapshot_uses_canonical_report_statistics():
    entries = MagicMock()
    entries.count.return_value = 4
    report = SimpleNamespace(
        entries=SimpleNamespace(all=lambda: entries),
        document=SimpleNamespace(title="시험 문서"),
        document_id=10,
        author=None,
        submitted_by_name="박철",
        title="공개 보고서",
        status="submitted",
    )

    with patch(
        "apps.domains.matchup.pdf_report.calculate_matchup_hit_statistics",
        return_value={"total_questions": 19, "hit_count": 17, "hit_rate": 17 / 19},
    ):
        snapshot = _snapshot_meta_from_report(report, snapshot_at=timezone.now())

    assert snapshot["total_entries"] == 4
    assert snapshot["counted_entries"] == 19
    assert snapshot["hit_count"] == 17
    assert snapshot["hit_rate"] == 0.895


class PublicMatchupShowcaseVisibilityTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(name="Showcase", code="showcase-visibility")
        self.owner = User.objects.create_user(
            username="showcase-owner",
            password="pw1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.owner, role="owner")

    def _request(self, method: str, path: str, data: dict | None = None, *, staff: bool = False):
        request_method = getattr(self.factory, method)
        request = request_method(path, data or {}, format="json")
        request.tenant = self.tenant
        if staff:
            force_authenticate(request, user=self.owner)
        return request

    def test_teaching_roles_cannot_publish_or_manage_private_snapshots(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant, title="Private", status=PublicMatchupShowcase.Status.DRAFT,
        )
        for role in ("teacher", "staff"):
            user = User.objects.create_user(
                username=f"showcase-{role}", tenant=self.tenant, is_staff=True, is_superuser=True,
            )
            TenantMembership.ensure_active(tenant=self.tenant, user=user, role=role)
            for method, action in (
                ("post", "publish"), ("post", "publish_upload"), ("patch", "partial_update"),
                ("post", "unpublish"), ("delete", "destroy"), ("get", "retrieve"),
            ):
                with self.subTest(role=role, action=action):
                    request = self._request(method, "/api/v1/landing-public/matchup-showcase/")
                    force_authenticate(request, user=user)
                    kwargs = {} if action in ("publish", "publish_upload") else {"pk": obj.pk}
                    response = PublicMatchupShowcaseViewSet.as_view({method: action})(request, **kwargs)
                    self.assertEqual(response.status_code, 404 if method == "get" else 403, response.data)
        obj.refresh_from_db()
        self.assertEqual(obj.status, PublicMatchupShowcase.Status.DRAFT)
        self.assertEqual(PublicMatchupShowcase.objects.count(), 1)

    def test_admin_can_update_and_reload_draft_without_global_flags(self):
        admin = User.objects.create_user(username="showcase-admin", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=admin, role="admin")
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant, title="Private", status=PublicMatchupShowcase.Status.DRAFT,
        )
        for method, action in (("patch", "partial_update"), ("get", "retrieve")):
            request = self._request(method, "/", {"title": "Updated"} if method == "patch" else {})
            force_authenticate(request, user=admin)
            response = PublicMatchupShowcaseViewSet.as_view({method: action})(request, pk=obj.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["title"], "Updated")

    def test_publish_retry_reuses_unexpired_published_snapshot(self):
        existing = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            hit_report_id_ref=42,
            title="Existing snapshot",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            snapshot_pdf_key="matchup-showcase-snapshots/existing.pdf",
            snapshot_pdf_bytes=123,
            snapshot_meta={"source": "generated"},
            snapshot_at=timezone.now(),
            created_by=self.owner,
        )
        request = self._request(
            "post",
            "/api/v1/landing-public/matchup-showcase/publish/",
            {"hit_report_id": 42},
            staff=True,
        )

        with (
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "get_matchup_hit_report_for_showcase",
                return_value=SimpleNamespace(id=42, title="Report", document_id=None),
            ),
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "build_matchup_snapshot_for_hit_report",
            ) as build_snapshot,
        ):
            response = PublicMatchupShowcaseViewSet.as_view({"post": "publish"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], existing.id)
        self.assertEqual(response.headers["X-Idempotent-Replay"], "true")
        self.assertEqual(PublicMatchupShowcase.objects.filter(tenant=self.tenant).count(), 1)
        build_snapshot.assert_not_called()

    def test_publish_retry_reuses_scheduled_snapshot(self):
        scheduled = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            hit_report_id_ref=43,
            title="Scheduled snapshot",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now() + timedelta(hours=1),
            snapshot_pdf_key="matchup-showcase-snapshots/scheduled.pdf",
            snapshot_pdf_bytes=123,
            snapshot_meta={"source": "generated"},
            snapshot_at=timezone.now(),
            created_by=self.owner,
        )
        request = self._request(
            "post",
            "/api/v1/landing-public/matchup-showcase/publish/",
            {"hit_report_id": 43},
            staff=True,
        )

        with (
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "get_matchup_hit_report_for_showcase",
                return_value=SimpleNamespace(id=43, title="Report", document_id=None),
            ),
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "build_matchup_snapshot_for_hit_report",
            ) as build_snapshot,
        ):
            response = PublicMatchupShowcaseViewSet.as_view({"post": "publish"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], scheduled.id)
        self.assertEqual(response.headers["X-Idempotent-Replay"], "true")
        self.assertEqual(PublicMatchupShowcase.objects.filter(tenant=self.tenant).count(), 1)
        build_snapshot.assert_not_called()

    def test_publish_after_expired_snapshot_creates_new_version(self):
        expired = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            hit_report_id_ref=44,
            title="Expired snapshot",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now() - timedelta(days=2),
            published_until=timezone.now() - timedelta(days=1),
            snapshot_pdf_key="matchup-showcase-snapshots/expired.pdf",
            snapshot_pdf_bytes=123,
            snapshot_meta={"source": "generated"},
            snapshot_at=timezone.now() - timedelta(days=2),
            created_by=self.owner,
        )
        request = self._request(
            "post",
            "/api/v1/landing-public/matchup-showcase/publish/",
            {"hit_report_id": 44},
            staff=True,
        )

        with (
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "get_matchup_hit_report_for_showcase",
                return_value=SimpleNamespace(id=44, title="Report", document_id=None),
            ),
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "build_matchup_snapshot_for_hit_report",
                return_value=(
                    "matchup-showcase-snapshots/new-version.pdf",
                    456,
                    {"source": "generated"},
                ),
            ) as build_snapshot,
        ):
            response = PublicMatchupShowcaseViewSet.as_view({"post": "publish"})(request)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotEqual(response.data["id"], expired.id)
        self.assertEqual(
            PublicMatchupShowcase.objects.filter(
                tenant=self.tenant,
                hit_report_id_ref=44,
            ).count(),
            2,
        )
        build_snapshot.assert_called_once_with(self.tenant, 44)

    def test_public_list_hides_future_published_snapshot(self):
        PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Future",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now() + timedelta(days=1),
            snapshot_pdf_key="matchup-showcase-snapshots/future.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request("get", "/api/v1/landing-public/matchup-showcase/")

        response = PublicMatchupShowcaseViewSet.as_view({"get": "list"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_public_retrieve_hides_future_published_snapshot(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Future",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now() + timedelta(days=1),
            snapshot_pdf_key="matchup-showcase-snapshots/future.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request("get", f"/api/v1/landing-public/matchup-showcase/{obj.id}/")

        response = PublicMatchupShowcaseViewSet.as_view({"get": "retrieve"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 404, response.data)

    def test_public_list_includes_static_preview_and_pdf_urls(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Published",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            snapshot_pdf_key="matchup-showcase-snapshots/published.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request("get", "/api/v1/landing-public/matchup-showcase/")

        response = PublicMatchupShowcaseViewSet.as_view({"get": "list"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        item = response.data["results"][0]
        self.assertEqual(
            item["preview_url"],
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/preview/?tenant={self.tenant.code}",
        )
        self.assertEqual(
            item["pdf_url"],
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/pdf/?tenant={self.tenant.code}",
        )

    def test_public_preview_returns_cached_jpeg(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Published",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            snapshot_pdf_key="matchup-showcase-snapshots/published.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "get",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/preview/",
        )

        with patch(
            "apps.domains.landing_public.api.views.matchup_showcase_views."
            "get_cached_matchup_preview",
            return_value=b"preview-jpeg",
        ):
            response = PublicMatchupShowcaseViewSet.as_view(
                {"get": "preview_image"},
            )(request, pk=obj.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual(response["Cache-Control"], "private, must-revalidate")
        self.assertEqual(response["X-Matchup-Preview-Cache"], "hit")
        self.assertEqual(response.content, b"preview-jpeg")

        conditional_request = self.factory.get(
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/preview/",
            HTTP_IF_NONE_MATCH=response["ETag"],
        )
        conditional_request.tenant = self.tenant
        conditional_response = PublicMatchupShowcaseViewSet.as_view(
            {"get": "preview_image"},
        )(conditional_request, pk=obj.id)

        self.assertEqual(conditional_response.status_code, 304)
        self.assertEqual(
            conditional_response["Cache-Control"],
            "private, must-revalidate",
        )

    def test_public_preview_cache_miss_does_not_render_pdf_in_request(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Uploaded",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            snapshot_pdf_key="matchup-showcase-snapshots/uploaded.pdf",
            snapshot_meta={"source": "user_upload_with_ref"},
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "get",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/preview/",
        )

        with (
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "get_cached_matchup_preview",
                return_value=None,
            ),
            patch(
                "apps.support.landing_public.matchup_preview."
                "render_matchup_pdf_preview",
            ) as render_mock,
        ):
            response = PublicMatchupShowcaseViewSet.as_view(
                {"get": "preview_image"},
            )(request, pk=obj.id)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Cache-Control"], "no-store")
        render_mock.assert_not_called()

    def test_public_pdf_requires_revalidation(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Published",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            snapshot_pdf_key="matchup-showcase-snapshots/published.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "get",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/pdf/",
        )

        with patch(
            "apps.infrastructure.storage.r2.get_object_bytes_r2_storage",
            return_value=b"%PDF-1.7",
        ):
            response = PublicMatchupShowcaseViewSet.as_view(
                {"get": "pdf_stream"},
            )(request, pk=obj.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, must-revalidate")

    def test_publish_upload_rejects_unreadable_pdf_before_storage(self):
        request = self.factory.post(
            "/api/v1/landing-public/matchup-showcase/publish-upload/",
            {
                "file": SimpleUploadedFile(
                    "broken.pdf",
                    b"not a pdf",
                    content_type="application/pdf",
                ),
            },
            format="multipart",
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.owner)

        with patch(
            "apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage",
        ) as upload_mock:
            response = PublicMatchupShowcaseViewSet.as_view(
                {"post": "publish_upload"},
            )(request)

        self.assertEqual(response.status_code, 400, response.data)
        upload_mock.assert_not_called()

    def test_publish_upload_cleans_storage_when_db_create_fails(self):
        request = self.factory.post(
            "/api/v1/landing-public/matchup-showcase/publish-upload/",
            {
                "file": SimpleUploadedFile(
                    "report.pdf",
                    b"%PDF-1.7 test payload",
                    content_type="application/pdf",
                ),
            },
            format="multipart",
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.owner)

        with (
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "render_matchup_pdf_preview",
                return_value=b"preview-jpeg",
            ),
            patch("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage"),
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "store_matchup_preview",
            ),
            patch.object(
                PublicMatchupShowcase.objects,
                "create",
                side_effect=RuntimeError("db unavailable"),
            ),
            patch(
                "apps.domains.landing_public.api.views.matchup_showcase_views."
                "delete_matchup_preview_assets",
            ) as cleanup_mock,
        ):
            response = PublicMatchupShowcaseViewSet.as_view(
                {"post": "publish_upload"},
            )(request)

        self.assertEqual(response.status_code, 500, response.data)
        cleanup_mock.assert_called_once()

    def test_republish_prewarms_preview_before_status_change(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Hidden",
            status=PublicMatchupShowcase.Status.HIDDEN,
            snapshot_pdf_key="matchup-showcase-snapshots/hidden.pdf",
            snapshot_meta={"source": "user_upload"},
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "patch",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/",
            {"status": PublicMatchupShowcase.Status.PUBLISHED},
            staff=True,
        )

        with patch(
            "apps.domains.landing_public.api.views.matchup_showcase_views."
            "get_or_create_matchup_preview",
            return_value=(b"preview-jpeg", "hit"),
        ) as prewarm:
            response = PublicMatchupShowcaseViewSet.as_view(
                {"patch": "partial_update"},
            )(request, pk=obj.id)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(prewarm.call_args.kwargs["require_cache_write"])
        obj.refresh_from_db()
        self.assertEqual(obj.status, PublicMatchupShowcase.Status.PUBLISHED)

    def test_user_upload_snapshot_keys_are_unique_for_same_file_name(self):
        first = _matchup_upload_snapshot_key(
            tenant_id=self.tenant.id,
            file_name=r"C:\fakepath\report.pdf",
        )
        second = _matchup_upload_snapshot_key(
            tenant_id=self.tenant.id,
            file_name=r"C:\fakepath\report.pdf",
        )

        self.assertNotEqual(first, second)
        self.assertTrue(first.endswith("_report.pdf"))
        self.assertNotIn("fakepath", first)

    def test_generated_snapshot_keys_are_unique_for_same_report(self):
        first = matchup_generated_snapshot_key(
            tenant_id=self.tenant.id,
            report_id=42,
        )
        second = matchup_generated_snapshot_key(
            tenant_id=self.tenant.id,
            report_id=42,
        )

        self.assertNotEqual(first, second)
        self.assertTrue(first.endswith(".pdf"))

    def test_public_list_hides_future_published_exam_showcase(self):
        PublicExamShowcase.objects.create(
            tenant=self.tenant,
            title="Future Exam",
            status=PublicExamShowcase.Status.PUBLISHED,
            published_at=timezone.now() + timedelta(days=1),
            rows=[{"display_name": "A", "score": 100}],
            summary={"count": 1},
        )
        request = self._request("get", "/api/v1/landing-public/showcase/")

        response = PublicExamShowcaseViewSet.as_view({"get": "list"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_public_retrieve_hides_future_published_exam_showcase(self):
        obj = PublicExamShowcase.objects.create(
            tenant=self.tenant,
            title="Future Exam",
            status=PublicExamShowcase.Status.PUBLISHED,
            published_at=timezone.now() + timedelta(days=1),
            rows=[{"display_name": "A", "score": 100}],
            summary={"count": 1},
        )
        request = self._request("get", f"/api/v1/landing-public/showcase/{obj.id}/")

        response = PublicExamShowcaseViewSet.as_view({"get": "retrieve"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 404, response.data)

    def test_patch_cannot_publish_without_snapshot(self):
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Draft without snapshot",
            status=PublicMatchupShowcase.Status.DRAFT,
        )
        request = self._request(
            "patch",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/",
            {"status": PublicMatchupShowcase.Status.PUBLISHED},
            staff=True,
        )

        response = PublicMatchupShowcaseViewSet.as_view({"patch": "partial_update"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 400, response.data)
        obj.refresh_from_db()
        self.assertEqual(obj.status, PublicMatchupShowcase.Status.DRAFT)

    def test_matchup_patch_rejects_invalid_published_at_without_mutating(self):
        original_until = timezone.now() + timedelta(days=5)
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Scheduled",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=timezone.now(),
            published_until=original_until,
            snapshot_pdf_key="matchup-showcase-snapshots/scheduled.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "patch",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/",
            {"published_at": "not-a-date", "published_until": ""},
            staff=True,
        )

        response = PublicMatchupShowcaseViewSet.as_view({"patch": "partial_update"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("published_at", response.data)
        obj.refresh_from_db()
        self.assertIsNotNone(obj.published_at)
        self.assertEqual(obj.published_until, original_until)

    def test_matchup_patch_rejects_invalid_published_until_without_mutating(self):
        original_at = timezone.now()
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Scheduled",
            status=PublicMatchupShowcase.Status.PUBLISHED,
            published_at=original_at,
            published_until=timezone.now() + timedelta(days=5),
            snapshot_pdf_key="matchup-showcase-snapshots/scheduled.pdf",
            snapshot_at=timezone.now(),
        )
        request = self._request(
            "patch",
            f"/api/v1/landing-public/matchup-showcase/{obj.id}/",
            {"published_at": "", "published_until": "not-a-date"},
            staff=True,
        )

        response = PublicMatchupShowcaseViewSet.as_view({"patch": "partial_update"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("published_until", response.data)
        obj.refresh_from_db()
        self.assertEqual(obj.published_at, original_at)

    def test_cross_tenant_superuser_cannot_preview_private_matchup_showcase(self):
        other_tenant = Tenant.objects.create(name="Other Showcase", code="showcase-other")
        other_superuser = User.objects.create_user(
            username="other-showcase-superuser",
            password="pw1234",
            tenant=other_tenant,
            is_staff=True,
            is_superuser=True,
        )
        obj = PublicMatchupShowcase.objects.create(
            tenant=self.tenant,
            title="Private Draft",
            status=PublicMatchupShowcase.Status.DRAFT,
        )
        request = self.factory.get(f"/api/v1/landing-public/matchup-showcase/{obj.id}/")
        request.tenant = self.tenant
        force_authenticate(request, user=other_superuser)

        response = PublicMatchupShowcaseViewSet.as_view({"get": "retrieve"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 404, response.data)

    def test_cross_tenant_superuser_cannot_preview_private_exam_showcase(self):
        other_tenant = Tenant.objects.create(name="Other Exam Showcase", code="exam-showcase-other")
        other_superuser = User.objects.create_user(
            username="other-exam-showcase-superuser",
            password="pw1234",
            tenant=other_tenant,
            is_staff=True,
            is_superuser=True,
        )
        obj = PublicExamShowcase.objects.create(
            tenant=self.tenant,
            title="Private Exam Draft",
            status=PublicExamShowcase.Status.DRAFT,
            rows=[{"display_name": "A", "score": 100}],
            summary={"count": 1},
        )
        request = self.factory.get(f"/api/v1/landing-public/showcase/{obj.id}/")
        request.tenant = self.tenant
        force_authenticate(request, user=other_superuser)

        response = PublicExamShowcaseViewSet.as_view({"get": "retrieve"})(request, pk=obj.id)

        self.assertEqual(response.status_code, 404, response.data)
