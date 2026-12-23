from datetime import timedelta
from unittest.mock import patch

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test.client import closing_iterator_wrapper
from django.urls import resolve
from django.utils import timezone

from apps.domains.community.models import (
    CommunityUserBlock, PostAttachment, PostEntity, PostMapping, ResourceFolder, ResourceRead, ResourceUse, ScopeNode,
)
from apps.domains.community.tests.test_p0_community_hardening import (
    CommunityHardeningFixture, Enrollment, Lecture, Student, TenantMembership, User,
)

from apps.infrastructure.storage.resource_watermark import open_document

LIBRARY = "resource-library/"
FOLDERS = "resource-folders/"
Session = apps.get_model("lectures", "Session")


class TestResourceLibrary(CommunityHardeningFixture):
    def setUp(self):
        super().setUp()
        with open_document() as doc:
            doc.new_page().insert_text((10, 25), "first")
            doc.new_page().set_rotation(90)
            self.pdf = doc.tobytes()
        self.post = self.visible_post
        self.post.post_type = "materials"
        self.post.save()
        self.file = self.add_file()
        self.path = f"posts/{self.post.pk}/"
        self.settings_path = self.path + "resource-settings/"
        self.item = self.path + f"attachments/{self.file.pk}/"
        copy = patch(
            "apps.infrastructure.storage.r2.copy_storage_object_to_file",
            side_effect=lambda *, key, destination, max_bytes: destination.write(self.pdf),
        )
        self.load = copy.start()
        self.addCleanup(copy.stop)
        signing = patch("apps.infrastructure.storage.r2.generate_presigned_get_url_storage", return_value="signed")
        self.signed = signing.start()
        self.addCleanup(signing.stop)

    def add_file(self, name="algebra.pdf"):
        return PostAttachment.objects.create(
            tenant=self.tenant, post=self.post, original_name=name,
            r2_key=f"tenants/{self.tenant.pk}/community/posts/{self.post.pk}/uploads/test/{name}",
            size_bytes=len(self.pdf), content_type="application/pdf",
        )

    def call(self, route, user=None, data=None, *, method="get", status=200, student=None):
        url = "/api/v1/community/" + route
        headers = {"HTTP_X_STUDENT_ID": str(student or self.student.pk)} if user == self.parent_user else {}
        request = self._request(method, user or self.teacher, url, data or {}, **headers)
        match = resolve(url.split("?")[0])
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, status, getattr(response, "data", None))
        if response.streaming:
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            # Direct view dispatch bypasses Django's test client. Restore its
            # streaming finalizer so request_finished cannot close the outer
            # PostgreSQL TestCase transaction between two downloads.
            return b"".join(closing_iterator_wrapper(response.streaming_content, response.close))
        return response.data

    def configure(self, level, *, status=200, version=None, **kwargs):
        return self.call(self.settings_path, data={
            "expected_version": version or self.call(self.settings_path)["version"],
            "attachments": [{"id": self.file.pk, "watermark": level}], **kwargs,
        }, method="put", status=status)

    def opened(self, user, action="preview", **kwargs):
        return self.call(self.item + "open/", user, {"action": action}, method="post", **kwargs)

    def test_shared_course_session_scopes_filters_and_revocation(self):
        # The shared fixture seeds explicit course nodes as well as the lecture signal's nodes.
        ScopeNode.objects.filter(lecture=self.hidden_lecture).exclude(pk=self.hidden_node.pk).delete()
        session = Session.objects.create(lecture=self.hidden_lecture, title="Second lecture", order=1)
        node = ScopeNode.objects.get(tenant=self.tenant, lecture=self.hidden_lecture, level="SESSION", session=session)
        PostMapping.objects.create(post=self.post, node=node)
        PostMapping.objects.create(post=self.post, node=self.foreign_node)
        hidden = ResourceFolder.objects.create(tenant=self.tenant, name="Private", identity_key="private")
        self.hidden_post.post_type = "notice"
        self.hidden_post.resource_folder = hidden
        self.hidden_post.save()
        student = self.student_user
        library = self.call(LIBRARY, student, {"q": "algebra", "unread": "1"})
        self.assertEqual((library["count"], library["unread_count"], library["folders"]), (1, 1, []))
        self.assertEqual(len(library["results"][0]["scopes"]), 1)
        self.assertNotIn("Hidden", str(self.call(self.path, student)))
        self.assertNotIn("Foreign", str(self.call(self.path, student)))
        self.assertEqual(self.call(LIBRARY, student, {"lecture_id": self.hidden_lecture.pk})["count"], 0)
        self.assertEqual(self.call(LIBRARY, student, {"folder_id": hidden.pk})["count"], 0)
        other = Enrollment.objects.create(tenant=self.tenant, student=self.student, lecture=self.hidden_lecture, status="ACTIVE")
        page = self.call(LIBRARY, student, {"lecture_id": self.hidden_lecture.pk, "post_type": "materials"})
        self.assertEqual(len(page["lectures"]), 2)
        self.assertEqual(page["results"][0]["scopes"][1]["session_id"], session.pk)
        self.assertEqual(page["results"][0]["scopes"][1]["session_title"], session.title)
        other.delete()
        Lecture.objects.filter(pk=self.visible_lecture.pk).update(is_active=False)
        self.assertEqual(self.call(LIBRARY, student)["count"], 0)
        self.call(self.path, student, status=404)
        self.call(self.item + "download/", student, status=404)
        self.opened(student, status=404)
        self.load.assert_not_called()

    def test_folder_settings_versions_atomicity_and_preservation(self):
        first = self.call(FOLDERS, data={"name": "  Week  1 "}, method="post", status=201)
        fid = first["items"][0]["id"]
        self.assertEqual(first["items"][0]["name"], "Week 1")
        self.call(FOLDERS, data={"name": "week 1"}, method="post", status=400)
        before = self.call(self.settings_path)
        self.configure("light", folder_id=fid)
        self.configure("off", version=before["version"], status=409)
        self.assertEqual(self.call(LIBRARY, self.student_user)["folders"][0]["id"], fid)
        route = f"{FOLDERS}{fid}/"
        self.call(route, data={"name": "New", "expected_version": first["version"]}, method="patch", status=409)
        current = self.call(FOLDERS)
        self.assertEqual(current["items"][0]["post_count"], 1)
        updated = self.call(route, data={"name": "New", "expected_version": current["version"]}, method="patch")
        self.call(route + "?expected_version=" + updated["version"], method="delete")
        after = self.call(self.settings_path)
        self.assertIsNone(after["folder_id"])
        self.assertEqual(after["attachments"][0]["watermark"], "light")
        self.assertTrue(PostMapping.objects.filter(post=self.post).exists())
        foreign = ResourceFolder.objects.create(tenant=self.other_tenant, name="Week 1", identity_key="week 1")
        self.configure("off", folder_id=foreign.pk, status=404)
        bad = self.add_file("slides.hwp")
        self.configure("strong", attachments=[
            {"id": self.file.pk, "watermark": "strong"}, {"id": bad.pk, "watermark": "normal"},
        ], status=400)
        self.assertEqual(self.call(self.settings_path)["attachments"][0]["watermark"], "light")

    def test_read_distinguishes_body_attachment_new_file_and_parent(self):
        student, parent = self.student_user, self.parent_user
        self.call(self.path + "read/", student, method="post")
        self.assertEqual(self.call(LIBRARY, student)["unread_count"], 1)
        self.assertEqual(self.opened(student), self.pdf)
        self.assertEqual(self.call(LIBRARY, student, {"unread": True})["count"], 0)
        self.assertEqual(self.call(LIBRARY, parent)["unread_count"], 1)
        self.assertEqual(self.opened(parent), self.pdf)
        self.assertFalse(self.call(LIBRARY, parent)["results"][0]["unread"])
        self.add_file("new.pdf")
        row = self.call(LIBRARY, student)["results"][0]
        self.assertTrue(row["unread"])
        self.assertEqual([f["unread"] for f in row["attachments"]], [False, True])
        self.assertEqual(ResourceRead.objects.count(), 2)
        self.assertEqual(ResourceUse.objects.count(), 2)

    def test_legacy_signed_url_only_for_unprotected_and_distinct_marked_copies(self):
        student, parent = self.student_user, self.parent_user
        self.assertEqual(self.call(self.path, student)["attachments"][0]["download_url"], "signed")
        self.assertEqual(self.call(self.item + "download/", student)["url"], "signed")
        self.assertFalse(ResourceUse.objects.exists())
        self.configure("normal")
        self.signed.reset_mock()
        for user in (student, parent, self.teacher):
            self.assertIsNone(self.call(self.path, user)["attachments"][0]["download_url"])
            self.assertEqual(self.call(self.item + "download/", user, status=409)["code"], "protected_attachment")
        self.signed.assert_not_called()
        self.assertEqual(self.opened(self.teacher, "download"), self.pdf)
        copies = {"student": self.opened(student), "parent": self.opened(parent, "download")}
        activity = self.call(self.item + "activity/")["items"]
        self.assertEqual(len(activity), 2)
        for row in activity:
            code = row["watermark_code"]
            self.assertRegex(code, r"^[0-9A-F]{16}$")
            for role, content in copies.items():
                with open_document(content) as doc:
                    for page in doc:
                        text = page.get_text()
                        self.assertEqual(code in text, role == row["actor_role"])
                        self.assertNotIn(self.student.name, text)
                        self.assertNotIn(self.student.phone, text)
            self.assertNotIn(code, str(self.call(LIBRARY, student)))
        self.configure("off")
        self.assertEqual(self.call(self.item + "download/", student)["url"], "signed")

    def test_distinct_actions_retry_and_unusual_downloads(self):
        now = timezone.now()
        for elapsed in (0, 5, 25, 31, 62, 93, 124):
            with patch("apps.domains.community.services.resource_files.timezone.now", return_value=now + timedelta(seconds=elapsed)):
                self.opened(self.student_user, "download")
                if elapsed < 30:
                    self.opened(self.student_user)
            row = self.call(self.item + "activity/")["items"][0]
            self.assertEqual(row["unusual"], elapsed >= 124)
        self.assertEqual((row["preview_count"], row["download_count"]), (1, 5))
        self.assertEqual(row["last_download_at"], now + timedelta(seconds=124))
        self.assertEqual(row["last_preview_at"], now)

    def test_failure_retry_withdrawal_and_protection_change_mid_read(self):
        student = self.student_user
        self.load.side_effect = IOError("storage")
        self.opened(student, status=503)
        self.configure("strong")
        self.load.side_effect = lambda **kw: kw["destination"].write(b"x" * len(self.pdf))
        self.opened(student, "download", status=422)
        self.assertFalse(ResourceRead.objects.exists())
        self.assertFalse(ResourceUse.objects.exists())

        def replace_policy(**kwargs):
            self.configure("off")
            return kwargs["destination"].write(self.pdf)

        self.load.side_effect = replace_policy
        self.opened(student, status=409)

        def withdraw(**kwargs):
            Enrollment.objects.filter(student=self.student).delete()
            return kwargs["destination"].write(self.pdf)

        self.load.side_effect = withdraw
        self.opened(student, status=404)
        self.assertFalse(ResourceUse.objects.exists())
        self.assertFalse(ResourceRead.objects.exists())
        self.call(self.path + "read/", student, method="post", status=404)

    def test_role_tenant_draft_malformed_and_selected_child_boundaries(self):
        for user in (self.student_user, self.parent_user):
            for route in (FOLDERS, self.settings_path, self.item + "activity/"):
                self.call(route, user, status=403)
        self.call(LIBRARY, self.teacher, status=403)
        self.call(LIBRARY, self.parent_user, student=999999, status=403)
        self.opened(self.parent_user, student=999999, status=403)
        alien = PostEntity.objects.create(tenant=self.other_tenant, post_type="notice", title="other")
        self.call(f"posts/{alien.pk}/resource-settings/", status=404)
        self.call(f"posts/{self.hidden_post.pk}/resource-settings/", status=404)
        self.post.published_at = timezone.now() + timedelta(days=1)
        self.post.save()
        self.assertEqual(self.call(LIBRARY, self.student_user)["count"], 0)
        self.call(self.path, self.student_user, status=404)
        self.opened(self.student_user, status=404)
        self.post.status = "draft"
        self.post.published_at = None
        self.post.save()
        self.opened(self.student_user, status=404)
        self.file.r2_key = f"tenants/{self.other_tenant.pk}/community/posts/{self.post.pk}/file.pdf"
        self.file.save()
        self.opened(self.teacher, status=503)
        self.load.assert_not_called()

    def test_parent_two_children_and_unmapped_notice(self):
        user = User.objects.create_user(username="comm_second", password="pw1234", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role="student")
        second = Student.objects.create(
            tenant=self.tenant, user=user, ps_number="S002", name="Second", parent=self.parent,
            phone="01011114444", parent_phone=self.parent.phone, omr_code="11114444",
        )
        self.opened(self.parent_user, student=second.pk, status=404)
        self.post.post_type = "notice"
        self.post.save()
        self.post.mappings.all().delete()
        self.configure("light")
        self.opened(self.parent_user)
        self.assertEqual(self.call(LIBRARY, self.parent_user, student=second.pk)["unread_count"], 1)
        self.opened(self.parent_user, student=second.pk)
        self.assertEqual(self.call(LIBRARY, user)["unread_count"], 1)
        activity = self.call(self.item + "activity/")["items"]
        self.assertEqual(len({row["watermark_code"] for row in activity}), 2)
        second.delete()
        self.assertEqual(len(self.call(self.item + "activity/")["items"]), 1)
        self.assertFalse(ResourceRead.objects.exclude(student=self.student).exists())

    @patch("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage")
    def test_draft_upload_protect_publish_and_replay(self, upload):
        created = self.call("posts/", data={
            "post_type": "notice", "status": "draft", "title": "Practice", "content": "Study",
            "node_ids": [self.visible_node.pk],
        }, method="post", status=201)
        path = f"posts/{created['id']}/"
        settings_path = path + "resource-settings/"

        def send():
            url = "/api/v1/community/" + path + "attachments/"
            request = self._request("post", self.teacher, url, {
                "files": [SimpleUploadedFile("practice.pdf", self.pdf, content_type="application/pdf")],
                "idempotency_key": "example_upload_token_0123",
            }, format="multipart")
            match = resolve(url)
            response = match.func(request, **match.kwargs)
            self.assertIn(response.status_code, (200, 201), response.data)
            return response.data[0]

        uploaded = send()
        self.assertTrue(uploaded["resource_open"] and uploaded["can_preview"])
        self.call(path, self.student_user, status=404)
        settings = self.call(settings_path)
        self.call(settings_path, method="put", data={
            "expected_version": settings["version"],
            "attachments": [{"id": uploaded["id"], "watermark": "strong"}],
        })
        self.assertIsNone(send()["download_url"])
        upload.assert_called_once()
        self.call(settings_path, data={"publish": True, "expected_version": settings["version"]}, method="put", status=409)
        self.call(path, self.student_user, status=404)
        reviewed = self.call(settings_path)
        self.assertTrue(reviewed["draft"])
        result = self.call(settings_path, data={"publish": True, "expected_version": reviewed["version"]}, method="put")
        self.assertFalse(result["draft"])
        row = self.call(LIBRARY, self.student_user, {"post_type": "notice"})["results"][0]
        self.assertEqual(row["attachments"][0]["id"], uploaded["id"])
        file_route = path + f"attachments/{uploaded['id']}/"
        self.call(file_route + "download/", self.student_user, status=409)
        content = self.call(file_route + "open/", self.student_user, {"action": "download"}, method="post")
        self.assertNotEqual(content, self.pdf)
        self.assertEqual(self.call(file_route + "activity/")["items"][0]["download_count"], 1)
        self.call(path, method="patch", data={"post_type": "board"}, status=400)
        self.call(path, method="patch", data={"status": "archived"})
        self.call(file_route + "open/", self.student_user, {"action": "preview"}, method="post", status=404)

    def test_limits_corrupt_documents_image_preview_and_community_block(self):
        with open_document() as doc:
            for _ in range(201):
                doc.new_page()
            self.pdf = doc.tobytes()
        self.file.size_bytes = len(self.pdf)
        self.file.save()
        self.configure("normal")
        self.opened(self.student_user, status=422)
        self.assertFalse(ResourceUse.objects.exists())
        self.configure("off")
        self.pdf = b"\xff\xd8\xff\xe0image"
        self.file.size_bytes = len(self.pdf)
        self.file.original_name = "image.JPEG"
        self.file.content_type = "image/jpeg"
        self.file.save()
        self.assertEqual(self.opened(self.student_user), self.pdf)
        self.configure("normal", status=400)
        self.add_file("image.heic")
        self.add_file("notes.hwp")
        files = self.call(self.path, self.student_user)["attachments"]
        self.assertTrue(all(item["resource_open"] for item in files))
        self.assertEqual([item["can_preview"] for item in files], [True, False, False])
        self.assertTrue(all(item["download_url"] for item in files))
        board = self.call(f"posts/{self.hidden_post.pk}/")["attachments"][0]
        self.assertFalse(board["resource_open"] or board["can_preview"])
        CommunityUserBlock.objects.create(tenant=self.tenant, user=self.teacher)
        self.configure("off", status=403)
        self.call(FOLDERS, data={"name": "unavailable"}, method="post", status=403)
