from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from academy.adapters.video.lesson_speech import collect, propose_chapters
from apps.core.management.commands.check_dev_alerts import rule_caption_failures
from apps.core.r2_paths import video_hls_master_path
from apps.domains.video.models import CaptionJob, LessonCaptions, VideoAccess
from apps.domains.video.tests import test_attendance_delivery as fixtures
from apps.worker.video_worker.lesson_caption_main import process

SERVICE = "apps.domains.video.services.lesson_captions."
ROWS = [{"start": 2500, "end": 5600, "text": "7번을 봅시다.", "chapter": "7번 풀이", "question": 7}]


class CaptionTests(APITestCase):
    user = fixtures.AttendanceDeliveryTests.user
    call = fixtures.AttendanceDeliveryTests.call
    enroll = fixtures.AttendanceDeliveryTests.enroll

    def setUp(self):
        fixtures.AttendanceDeliveryTests.setUp(self)
        self.video.hls_path = video_hls_master_path(self.tenant.pk, self.video.pk)
        self.video.allow_skip = True
        self.video.save()
        self.path = self.staff_url + "captions/"
        self.read_path = self.path + "viewer/"

    def edit(self, action, *, version=None, status=200, **kw):
        return self.call(self.path, "put", {
            "action": action, "expected_version": version or self.call(self.path)["version"], **kw,
        }, status=status)

    def learner(self, *, status=200, actor=None):
        return self.call(self.read_path, payload={"enrollment_id": self.enrollment.pk},
                         actor=actor or self.student_user, status=status)

    def test_publish_only_reviewed_and_allowed(self):
        self.call(self.path, actor=self.student_user, status=403)
        self.edit("publish", status=400)
        self.edit("publish", confirmed=True, status=400)
        initial = self.call(self.path)
        self.edit("save", cues=ROWS)
        self.assertEqual(self.learner(), {"cues": []})
        self.edit("publish", confirmed=True, version=initial["version"], status=409)
        self.edit("publish", confirmed=True)
        self.assertEqual(self.learner()["cues"], ROWS)
        with override_settings(SECRET_KEY="rotated-test-api"):
            self.assertEqual(self.learner()["cues"], ROWS)
        self.learner(actor=self.parent_user, status=403)
        self.edit("save", cues=[dict(ROWS[0], text="바꾸는 중")])
        self.assertEqual(self.learner()["cues"], ROWS)
        restriction = VideoAccess.objects.create(
            video=self.video, enrollment=self.enrollment, access_mode="FREE_REVIEW", block_seek=True,
        )
        self.assertEqual(self.learner()["cues"], [])
        restriction.delete()
        self.edit("withdraw")
        self.assertEqual(self.learner()["cues"], [])

    def test_limited_review_preserves_draft_but_prevents_publication(self):
        self.edit("save", cues=ROWS)
        self.video.review_watch_limit_enabled = True
        self.video.save(update_fields=["review_watch_limit_enabled"])
        self.assertTrue(self.call(self.path)["review_limited"])
        self.edit("publish", confirmed=True, status=400)
        self.assertEqual(self.call(self.path)["draft"], ROWS)
        self.assertFalse(self.call(self.path)["published"])

    def test_malformed_and_cross_tenant_source(self):
        for cues in [[], ROWS * 2, [dict(ROWS[0], end=600001)], [dict(ROWS[0], question=0)]]:
            self.edit("save", cues=cues, status=400)
        self.video.hls_path = video_hls_master_path(self.tenant.pk + 1, self.video.pk)
        self.video.save()
        self.call(self.path, status=404)

    @patch.dict("os.environ", AWS_BATCH_JOB_ID="qa-caption")
    @patch(SERVICE + "_batch_target", return_value=("queue", "definition", "region"))
    @patch(SERVICE + "submit_lesson_caption_job", return_value="submitted")
    def test_batch_replay_and_draft_preservation(self, submit, _target):
        saved = [dict(ROWS[0], text="직접 편집")]
        self.edit("save", cues=saved)
        with self.captureOnCommitCallbacks(execute=True):
            self.edit("generate", confirmed=True)
            self.edit("generate", confirmed=True)
        submit.assert_called_once()
        attempt = CaptionJob.objects.get().attempt
        with override_settings(SECRET_KEY="isolated-test-worker"), patch(
            "apps.worker.video_worker.lesson_caption_main.transcribe", return_value=ROWS,
        ) as decode:
            self.assertTrue(process(attempt))
            self.assertFalse(process(attempt))
            decode.assert_called_once()
        current = self.call(self.path)
        self.assertEqual(current["proposal"], ROWS)
        self.assertEqual(current["draft"], saved)
        self.assertEqual(self.learner()["cues"], [])
        self.assertEqual(current["state"], "ready")
        self.video.duration += 1
        self.video.save()
        self.assertTrue(self.call(self.path)["media_changed"])
        self.edit("publish", confirmed=True, status=409)

    @patch(SERVICE + "_batch_target", return_value=("queue", "definition", "region"))
    @patch(SERVICE + "submit_lesson_caption_job", side_effect=RuntimeError("private"))
    def test_failure_signal_and_rate_guard(self, submit, _target):
        for _ in range(3):
            with self.captureOnCommitCallbacks(execute=True):
                self.edit("generate", confirmed=True)
            self.assertEqual(self.call(self.path)["failure"], "queue")
        self.assertEqual(rule_caption_failures()["total"], 3)
        self.assertNotIn("private", str(rule_caption_failures()))
        self.edit("generate", confirmed=True, status=400)
        self.assertEqual(submit.call_count, 3)
        self.assertFalse(LessonCaptions.objects.get().published)

    @patch.dict("os.environ", {
        "AWS_BATCH_JOB_ID": "12345678-1234-1234-1234-123456789abc",
        "ACADEMY_RUNTIME_ENV": "development",
        "DJANGO_SETTINGS_MODULE": "apps.api.config.settings.test",
    })
    @override_settings(R2_VIDEO_BUCKET="academy-development-artifacts")
    def test_isolated_caption_cli_and_cleanup(self):
        from unittest.mock import Mock

        from django.db import connection

        from apps.core.models import Tenant, User
        from apps.worker.video_worker.lesson_caption_canary import _FixtureReader, verify_caption_processing

        bucket = "academy-development-artifacts"
        prefix = "qa-homework-preview/12345678-1234-1234-1234-123456789abc/hls/"
        names = ("master.m3u8", "v0/index.m3u8", "v0/index0.ts")
        keys = [prefix + name for name in names]
        storage = Mock()
        master = self.video.hls_path
        reader = _FixtureReader(storage, bucket, master, keys)
        for other, key in ((bucket, master + ".bak"), (bucket, master + "/../master.m3u8"), ("other", master)):
            with self.assertRaisesRegex(RuntimeError, "caption_fixture_mismatch"):
                reader.get_object(Bucket=other, Key=key)
        for bad in (keys + ["qa-homework-preview/foreign/hls/master.m3u8"], [], keys + [prefix + "../extra"]):
            with self.assertRaisesRegex(RuntimeError, "caption_fixture_mismatch"):
                _FixtureReader(storage, bucket, master, bad)
        storage.get_object.assert_not_called()

        def read_fixture(*, client, bucket, master_key, output):
            for name in names:
                client.get_object(Bucket=bucket, Key=master_key.removesuffix("master.m3u8") + name)
            output.write_bytes(b"synthetic")

        def counts():
            return [model.objects.count() for model in (Tenant, User, CaptionJob, LessonCaptions)]

        before = counts()
        with patch.dict(connection.settings_dict, NAME="academy_api_development"), patch(
            "academy.adapters.video.playback_export._remux_stored_rendition", side_effect=read_fixture,
        ), patch("academy.adapters.video.lesson_speech.decode", return_value=ROWS) as decode, patch(
            "django.setup", side_effect=AssertionError("Do not reconfigure a running Django app"),
        ):
            verify_caption_processing(storage, bucket, keys)
            self.assertEqual(counts(), before)
            decode.assert_called_once()
            self.assertEqual([call.kwargs["Key"] for call in storage.get_object.call_args_list], keys)
            decode.return_value = [dict(ROWS[0], text="wrong language")]
            with self.assertRaisesRegex(RuntimeError, "caption_publication_boundary_failed"):
                verify_caption_processing(storage, bucket, keys)
            self.assertEqual(counts(), before)

    def test_standalone_caption_entrypoint_still_initializes_django(self):
        from uuid import uuid4

        from apps.worker.video_worker import lesson_caption_main

        attempt = uuid4()
        with patch.dict("os.environ", {"AWS_BATCH_JOB_ID": "synthetic", "DJANGO_SETTINGS_MODULE": "test"}), patch(
            "sys.argv", ["lesson_caption_main", str(attempt)],
        ), patch("django.apps.apps", ready=False), patch("django.setup") as setup, patch.object(
            lesson_caption_main, "process", return_value=True,
        ) as process_job:
            self.assertEqual(lesson_caption_main.main(), 0)
            setup.assert_called_once_with()
            process_job.assert_called_once_with(attempt)

    def test_question_chapters_and_bounded_offsets(self):
        cues = []
        collect([{"offsets": {"from": 0, "to": 3200}, "text": "  7번을 봅시다. "}],
                offset=2500, end=5600, cues=cues)
        self.assertEqual(propose_chapters(cues), ROWS)
