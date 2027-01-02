from unittest.mock import patch

from django.apps import apps
from django.urls import resolve
from django.utils import timezone

from apps.core.models import TenantMembership
from apps.domains.community.models import (
    CommunityNotification, PostEntity, PostMapping, PostReply, QnaLectureOwner, QnaPostEnrollment,
)
from apps.domains.community.tests.test_p0_community_hardening import (
    CommunityHardeningFixture, Enrollment, Lecture, User,
)


DIRECTORY = "admin/qna-assignments/"
STUDENT = "qna-lectures/"


class QnaAssignmentTests(CommunityHardeningFixture):
    def setUp(self):
        super().setUp()
        self.lecture_id = self.visible_lecture.pk
        self.enrollment = Enrollment.objects.get(student=self.student)
        created = patch("apps.domains.community.services.qna_notifications.notify_qna_created")
        self.created = created.start()
        self.addCleanup(created.stop)
        replied = patch("apps.domains.community.api.views.post_views.get_reply_event_notifier")
        self.replied = replied.start()
        self.replied.return_value.return_value = True
        self.addCleanup(replied.stop)

    def call(self, path, user=None, data=None, method="get", status=200):
        url = "/api/v1/community/" + path
        headers = {"HTTP_X_STUDENT_ID": str(self.student.pk)} if user == self.parent_user else {}
        request = self._request(method, user or self.owner, url, data or {}, **headers)
        match = resolve(url)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def assign(self, user_id, *, current=None, **kwargs):
        return self.call(DIRECTORY, method="put", data={
            "expected_version": (current or self.call(DIRECTORY))["version"],
            "items": [{"lecture_id": self.lecture_id, "teacher_id": user_id}],
        }, **kwargs)

    def post(self, *, user=None, status=201, **data):
        return self.call("posts/", user or self.student_user, {
            "title": "Private", "content": "My question", "node_ids": [], "post_type": "qna", **data,
        }, "post", status)

    def queue(self, mode="all", *, user=None, **params):
        return self.call("admin/posts/", user or self.teacher, {
            "post_type": "qna", "qna_assignment": mode, "qna_filter": "all", **params,
        })

    def test_student_creation_assignment_handoff_and_real_reply_no_extra_delivery(self):
        self.assertEqual(self.call(STUDENT, self.student_user), {
            "lectures": [{"id": self.lecture_id, "title": self.visible_lecture.title}],
        })
        created = self.post(qna_lecture_id=self.lecture_id)
        post_id = created["id"]
        self.assertEqual(created["qna_lecture_id"], self.lecture_id)
        self.assertNotIn("qna_assignment", created)
        self.assertFalse(PostMapping.objects.filter(post_id=post_id).exists())
        self.assertEqual(QnaPostEnrollment.objects.get(post_id=post_id).enrollment_id, self.enrollment.pk)
        self.created.assert_called_once()
        self.assertEqual(self.queue("unassigned")["results"][0]["qna_assignment"]["state"], "unassigned")
        before = self.call(DIRECTORY)
        self.assertEqual(before["unassigned_pending"], 1)
        self.assertNotIn("Private", str(before))
        self.assertTrue(before["can_manage"])
        self.assertEqual({m["id"] for m in before["teachers"]}, {self.teacher.pk, self.owner.pk})
        self.assign(self.teacher.pk)
        self.assign(None, current=before, status=409)
        info = self.call(DIRECTORY, self.teacher)
        self.assertFalse(info["can_manage"])
        self.assertEqual((info["my_pending"], info["unassigned_pending"]), (1, 0))
        selected = self.queue("mine", lecture_id=self.lecture_id, q="Visible")
        self.assertEqual(selected["qna_counts"], {"all": 1, "pending": 1, "resolved": 0})
        self.assertEqual(selected["count"], 1)
        detail = self.call(f"posts/{post_id}/", self.teacher)
        self.assertEqual(detail["qna_assignment"], selected["results"][0]["qna_assignment"])
        self.assertTrue(detail["qna_assignment"]["is_mine"])
        self.assertEqual(detail["qna_assignment"]["teacher_name"], self.teacher.name)
        self.assign(self.owner.pk)
        self.assertEqual(self.queue("mine")["count"], 0)
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 0)
        self.assertEqual(self.call(DIRECTORY)["my_pending"], 1)
        self.assertFalse(CommunityNotification.objects.exists())
        self.assertEqual(self.queue("mine", user=self.owner)["count"], 1)
        # A routing decision does not take existing reply permission away from other teachers.
        self.call(f"posts/{post_id}/replies/", self.teacher, {"content": "Answer"}, "post", 201)
        self.assertEqual(self.replied.return_value.call_count, 1)
        self.assertEqual(self.call(DIRECTORY)["my_pending"], 0)
        self.assertEqual(self.queue("mine", user=self.owner)["qna_counts"]["resolved"], 1)
        self.assign(None)
        self.assertEqual(self.queue("unassigned")["count"], 1)
        self.assertEqual(self.call(DIRECTORY)["unassigned_pending"], 0)
        self.assertEqual(self.created.call_count, 1)

    def test_teacher_mobile_filter_and_unfiltered_badge(self):
        self.assign(self.teacher.pk)
        self.post(qna_lecture_id=self.lecture_id)
        self.post(category_label=self.visible_lecture.title)
        query = {
            "post_type": "qna", "qna_assignments": 1, "qna_assignment": "mine",
            "page_size": 50, "ordering": "-created_at",
        }
        mobile = self.call("posts/", self.teacher, query)
        self.assertEqual(mobile["count"], 1)
        self.assertTrue(mobile["results"][0]["qna_assignment"]["is_mine"])
        filtered = self.call("posts/", self.teacher, {**query, "q": "not-matching"})
        self.assertEqual(filtered["count"], 0)
        self.assertEqual((filtered["my_pending"], filtered["unassigned_pending"]), (1, 1))
        self.assertNotIn("my_pending", self.call("posts/", self.teacher, {"post_type": "qna"}))
        self.call("posts/", self.student_user, query, status=403)
        self.call("posts/", self.parent_user, query, status=403)
        self.call("posts/", self.teacher, {"post_type": "counsel", "qna_assignment": "mine"}, status=400)
        self.assertEqual(self.queue("unassigned")["results"][0]["qna_assignment"]["state"], "no_lecture")

    def test_private_parent_support_and_counsel_do_not_route(self):
        self.assign(self.teacher.pk)
        self.call(STUDENT, self.parent_user, status=403)
        self.call(DIRECTORY, self.student_user, status=403)
        self.call(DIRECTORY, self.parent_user, status=403)
        self.post(user=self.parent_user, qna_lecture_id=self.lecture_id, status=403)
        self.post(post_type="counsel", qna_lecture_id=self.lecture_id, status=403)
        parent = self.post(user=self.parent_user)
        self.post(post_type="counsel")
        PostMapping.objects.create(post_id=parent["id"], node=self.visible_node)
        for extra in ({"status": "draft"}, {"support_kind": "bug"}):
            row = PostEntity.objects.create(
                tenant=self.tenant, post_type="qna", title="Hidden", created_by=self.student,
                author_role="student", **extra,
            )
            PostMapping.objects.create(post=row, node=self.visible_node)
        self.assertNotIn("qna_lecture_id", parent)
        self.assertEqual(self.queue("mine")["count"], 0)
        self.assertEqual(self.queue("unassigned")["count"], 0)
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 0)
        self.assertIsNone(self.call(f"posts/{parent['id']}/", self.teacher)["qna_assignment"])
        student = self.post(qna_lecture_id=self.lecture_id)
        for user in (self.student_user, self.parent_user):
            self.assertNotIn("qna_assignment", self.call(f"posts/{student['id']}/", user))
            rows = self.call("posts/", user, {"post_type": "qna"})
            self.assertTrue(all("qna_assignment" not in row for row in rows))

    def test_active_staff_and_active_enrollment_are_rechecked_without_cached_recipients(self):
        staff = apps.get_model("staffs", "Staff").objects.create(
            tenant=self.tenant, user=self.teacher, name="QA assistant", position="ASSISTANT",
        )
        self.assign(self.teacher.pk)
        post_id = self.post(qna_lecture_id=self.lecture_id)["id"]
        membership = TenantMembership.objects.get(tenant=self.tenant, user=self.teacher)
        for target in (staff, membership, self.teacher):
            target.is_active = False
            target.save(update_fields=["is_active"])
            current = self.call(DIRECTORY)
            self.assertNotIn(self.teacher.pk, [row["id"] for row in current["teachers"]])
            self.assertEqual(current["unassigned_pending"], 1)
            route = self.queue("unassigned", user=self.owner)["results"][0]["qna_assignment"]
            self.assertEqual((route["state"], route["teacher_id"], route["teacher_name"]), ("inactive", None, ""))
            self.assign(self.teacher.pk, status=400)
            target.is_active = True
            target.save(update_fields=["is_active"])
        self.enrollment.status = "INACTIVE"
        self.enrollment.save(update_fields=["status"])
        self.assertEqual(self.queue("mine")["count"], 0)
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 0)
        self.assertIsNone(self.call(f"posts/{post_id}/", self.teacher)["qna_assignment"])
        self.assertEqual(self.call(STUDENT, self.student_user)["lectures"], [])
        self.post(qna_lecture_id=self.lecture_id, status=400)
        self.enrollment.delete()
        self.assertFalse(QnaPostEnrollment.objects.filter(post_id=post_id).exists())
        self.assertTrue(PostEntity.objects.filter(pk=post_id).exists())

    def test_foreign_unenrolled_and_invalid_batch_never_change_saved_questions(self):
        other = User.objects.create_user(username="qa-foreign", name="QA", tenant=self.other_tenant)
        TenantMembership.ensure_active(tenant=self.other_tenant, user=other, role="teacher")
        self.assign(self.teacher.pk, user=self.teacher, status=403)
        self.assign(other.pk, status=400)
        self.assign(self.student_user.pk, status=400)
        for bad in (self.hidden_lecture.pk, self.foreign_lecture.pk, True, "abc"):
            self.post(qna_lecture_id=bad, status=400)
        self.assertFalse(QnaPostEnrollment.objects.exists())
        self.created.assert_not_called()
        change = {"lecture_id": self.lecture_id, "teacher_id": self.teacher.pk}
        for second in (change, {**change, "lecture_id": self.foreign_lecture.pk}, {"lecture_id": self.hidden_lecture.pk}):
            self.call(DIRECTORY, data={
                "expected_version": self.call(DIRECTORY)["version"], "items": [change, second],
            }, method="put", status=400)
        self.assertFalse(QnaLectureOwner.objects.exists())
        self.call("admin/posts/", self.teacher, {"post_type": "qna", "qna_assignment": "other"}, status=400)
        self.call("admin/posts/", self.teacher, {"post_type": "counsel", "qna_assignment": "mine"}, status=400)

    def test_parent_trash_requires_the_same_actor_and_child(self):
        question = self.post(user=self.parent_user)
        self.call(f"posts/{question['id']}/", self.parent_user, method="delete", status=204)
        [item] = self.call("posts/qna-trash/", self.parent_user)["results"]
        self.assertEqual(self.call("posts/qna-trash/", self.student_user)["count"], 0)
        self.assertEqual(self.call("posts/qna-trash/", self.owner)["count"], 0)
        path = f"posts/qna-trash/{item['id']}/restore/"
        self.call(path, self.student_user, method="post", status=404)
        url = "/api/v1/community/" + path
        endpoint = resolve(url)
        denied = endpoint.func(self._request("post", self.parent_user, url, {}), **endpoint.kwargs)
        self.assertEqual(denied.status_code, 403)
        self.call(path, self.parent_user, method="post")
        self.assertEqual(self.call(f"posts/{question['id']}/", self.parent_user)["author_role"], "parent")

    def test_legacy_only_unambiguous_valid_scope_routes_no_label_guess(self):
        self.assign(self.teacher.pk)
        post = self.post(category_label="Visible Lecture")
        self.assertIsNone(post["qna_lecture_id"])
        self.assertEqual(self.queue("mine")["count"], 0)
        PostMapping.objects.create(post_id=post["id"], node=self.visible_node)
        self.assertEqual(self.queue("mine")["count"], 1)
        PostReply.objects.create(tenant=self.other_tenant, post_id=post["id"], content="Foreign")
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 1)
        for node in (self.hidden_node, self.foreign_node):
            extra = PostMapping.objects.create(post_id=post["id"], node=node)
            self.assertEqual(self.queue("mine")["count"], 0)
            self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 0)
            if node == self.foreign_node:
                for viewer in (self.student_user, self.teacher):
                    detail = self.call(f"posts/{post['id']}/", viewer)
                    self.assertNotIn(self.foreign_lecture.title, str(detail))
            extra.delete()
        Lecture.objects.filter(pk=self.lecture_id).update(is_active=False)
        self.assertEqual(self.queue("mine")["count"], 0)
        self.assertEqual(self.call(STUDENT, self.student_user)["lectures"], [])

    def test_batch_assignment_distinct_lectures_user_withdrawal_and_post_cleanup(self):
        Enrollment.objects.create(tenant=self.tenant, student=self.student, lecture=self.hidden_lecture)
        p1 = self.post(qna_lecture_id=self.lecture_id)
        p2 = self.post(qna_lecture_id=self.hidden_lecture.pk)
        saved = self.call(DIRECTORY, method="put", data={
            "expected_version": self.call(DIRECTORY)["version"], "items": [
                {"lecture_id": self.lecture_id, "teacher_id": self.teacher.pk},
                {"lecture_id": self.hidden_lecture.pk, "teacher_id": self.owner.pk},
            ],
        })
        self.assertEqual(saved["my_pending"], 1)
        self.assertEqual(self.queue("mine")["results"][0]["id"], p1["id"])
        self.assertEqual(self.queue("mine", user=self.owner)["results"][0]["id"], p2["id"])
        self.assertEqual(self.queue("mine", lecture_id=self.hidden_lecture.pk)["count"], 0)
        self.call(f"posts/{p1['id']}/", self.student_user, {"qna_lecture_id": self.hidden_lecture.pk},
                  method="patch", status=400)
        self.call(f"posts/{p1['id']}/", self.student_user, method="delete", status=204)
        self.assertTrue(QnaPostEnrollment.objects.filter(post_id=p1["id"], enrollment=self.enrollment).exists())
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 0)
        [entry] = self.call("posts/qna-trash/", self.student_user)["results"]
        self.call(f"posts/qna-trash/{entry['id']}/restore/", self.student_user, method="post")
        self.assertEqual(self.call(DIRECTORY, self.teacher)["my_pending"], 1)
        self.assertEqual(self.queue("mine")["results"][0]["id"], p1["id"])
        apps.get_model("students", "Student").objects.filter(pk=self.student.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.call(DIRECTORY)["my_pending"], 0)
        self.assertEqual(self.queue("mine", user=self.owner)["count"], 0)
