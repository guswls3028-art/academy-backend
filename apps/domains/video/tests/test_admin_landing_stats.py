from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.video.models import Video
from apps.domains.video.views.admin_landing_stats_view import AdminVideosLandingStatsView


class VideoLandingStatsTests(TestCase):
    def test_counts_and_recent_lists_share_the_same_visible_videos(self):
        tenant = Tenant.objects.create(name="Video QA", code="video-stats")
        user = get_user_model().objects.create_user(username="video-stats-owner", tenant=tenant)
        TenantMembership.ensure_active(tenant=tenant, user=user, role="owner")
        videos = [Video(tenant=tenant, title=value, status=value) for value in Video.Status.values]
        Video.objects.bulk_create(videos)
        Video.objects.filter(tenant=tenant, status=Video.Status.READY).update(
            created_at=timezone.now() - timedelta(days=9)
        )
        other = Tenant.objects.create(name="Other QA", code="video-stats-other")
        Video.objects.create(tenant=other, title="Other", status=Video.Status.FAILED)
        Video.objects.create(tenant=tenant, title="Removed", status=Video.Status.FAILED, deleted_at=timezone.now())
        request = APIRequestFactory().get("/api/v1/media/admin/videos/landing-stats/")
        request.tenant = tenant
        force_authenticate(request, user=user)
        with CaptureQueriesContext(connection) as queries:
            response = AdminVideosLandingStatsView.as_view()(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([response.data[key] for key in ("total", "ready", "processing", "failed", "uploaded_last_7d")],
                         [5, 1, 3, 1, 4])
        self.assertEqual({video["status"] for video in response.data["processing_top"]}, {"PENDING", "UPLOADED", "PROCESSING"})
        self.assertEqual([video["title"] for video in response.data["failed_top"]], ["FAILED"])
        video_reads = [query for query in queries if Video._meta.db_table in query["sql"]]
        self.assertEqual(len(video_reads), 3)
