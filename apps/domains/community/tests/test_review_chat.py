from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models.deletion import RestrictedError
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.domains.community.models import ReviewChatMessage, ReviewChatRoom
from apps.support.students.lifecycle import permanently_delete_students, soft_delete_student


ROOT = "/api/v1/community/review-chat/"


HOST = "qa-community-test.example.test"


class ReviewChatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="qa-community-school", name="QA", is_active=True)
        cls.other = Tenant.objects.create(code="qa-chat-other", name="QA", is_active=True)
        TenantDomain.objects.create(host=HOST, tenant=cls.tenant, is_primary=False)
        TenantDomain.objects.create(host="qa-chat.example.test", tenant=cls.other, is_primary=False)
        cls.owner = cls.person("owner", "01")
        cls.teacher = cls.person("teacher", "02")
        cls.assistant = cls.person("staff", "03")
        cls.student = cls.person("student", "04")
        cls.peer = cls.person("student", "05")
        cls.third = cls.person("student", "06")
        cls.parent = cls.person("parent", "07")
        cls.foreign = cls.person("teacher", "08", cls.other)
        cls.lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=cls.tenant, title="QA lecture", name="QA", subject="QA",
        )
        cls.section = apps.get_model("lectures", "Section").objects.create(
            tenant=cls.tenant, lecture=cls.lecture, label="A", day_of_week=1, start_time="09:00",
        )
        enrollment = apps.get_model("enrollment", "Enrollment")
        for member in (cls.student, cls.peer):
            record = enrollment.objects.create(
                tenant=cls.tenant, student=member.user.student_profile, lecture=cls.lecture,
            )
            if member == cls.student:
                cls.enrolled = record
                apps.get_model("lectures", "SectionAssignment").objects.create(
                    tenant=cls.tenant, enrollment=record, class_section=cls.section,
                )

    @classmethod
    def person(cls, role, number, tenant=None):
        tenant = tenant or cls.tenant
        user = get_user_model().objects.create_user(username="qa-chat-" + number, tenant=tenant, name="QA " + number)
        if role == "student":
            apps.get_model("students", "Student").objects.create(
                tenant=tenant, user=user, name="QA student " + number, ps_number="QAC" + number, omr_code="000000" + number,
            )
        return TenantMembership.ensure_active(user=user, tenant=tenant, role=role)

    def api(self, member, method, path, body=None, host=HOST):
        client = APIClient()
        client.force_authenticate(member.user)
        return getattr(client, method)(ROOT + path, body or {}, format="json", secure=True, HTTP_HOST=host)

    def rooms(self, me):
        response = self.api(me, "get", "rooms/")
        self.assertEqual(response.status_code, 200, response.content)
        return {room["id"]: room for room in response.json()["rooms"]}

    def open(self, me, *peers):
        return self.api(me, "post", "direct/", {"member_ids": [p.pk for p in peers]})

    def send(self, me, room, text="QA message", key=None):
        return self.api(me, "post", f"rooms/{room}/messages/", {"client_id": str(key or uuid4()), "body": text})

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    @patch("apps.support.teacher_app.chat_push.deliver")
    def test_opted_in_chat_devices_receive_only_current_unread_staff_messages(self, deliver):
        from base64 import b64encode

        from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        from apps.core.models import Program
        from apps.support.teacher_app.chat_push import dispatch_chat_pushes

        jobs = apps.get_model("teacher_app", "ChatPushDelivery").objects
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=self.parent.user, name="QA parent", phone="01000007123")
        student = self.student.user.student_profile
        student.parent = parent
        student.save(update_fields=["parent"])
        point = generate_private_key(SECP256R1()).public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)

        def device(member, verb="subscribe", suffix=None):
            client = APIClient()
            client.force_authenticate(member.user)
            return client.post(f"/api/v1/student/push/{verb}/?chat=1", {
                "endpoint": "https://web.push.apple.com/qa-" + str(suffix or member.pk),
                "p256dh_key": b64encode(point).decode(), "auth_key": b64encode(bytes(16)).decode(),
            }, format="json", secure=True, HTTP_HOST=HOST)

        with self.settings(STUDENT_VAPID_PUBLIC_KEY="test", STUDENT_VAPID_PRIVATE_KEY="test"):
            self.assertEqual(device(self.student).status_code, 403)
            Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
            self.assertEqual(device(self.teacher).status_code, 403)
            for member in (self.student, self.peer, self.parent):
                self.assertEqual(device(member).status_code, 200)
                self.assertEqual(device(member, "status").json(), {"subscribed": True})
            self.assertEqual(device(self.parent, suffix=self.student.pk).status_code, 409)
            room = self.open(self.teacher, self.student).json()["rooms"][0]["id"]
            key = uuid4()
            mid = self.send(self.teacher, room, key=key).json()["id"]
            self.send(self.teacher, room, key=key)
            self.assertEqual(jobs.count(), 1)
            self.api(self.student, "post", f"rooms/{room}/read/", {"message_id": mid})
            self.assertEqual(dispatch_chat_pushes(), 0)
            deliver.assert_not_called()
            self.send(self.teacher, f"section-{self.section.pk}")
            self.send(self.teacher, room)
            self.assertEqual(jobs.count(), 2)
            self.assertEqual(dispatch_chat_pushes(), 0)
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.args[0].user_id, self.student.user_id)
            self.send(self.teacher, f"lecture-{self.lecture.pk}")
            self.enrolled.status = "INACTIVE"
            self.enrolled.save(update_fields=["status"])
            self.assertEqual(device(self.peer, "unsubscribe").status_code, 200)
            self.assertEqual(dispatch_chat_pushes(), 0)
            self.assertEqual(deliver.call_count, 1)
            parent_room = self.open(self.teacher, self.parent).json()["rooms"][0]["id"]
            self.send(self.teacher, parent_room)
            self.assertEqual(dispatch_chat_pushes(), 0)
            self.assertEqual(deliver.call_args.args[0].user_id, self.parent.user_id)
            self.send(self.teacher, parent_room)
            student.parent = None
            student.save(update_fields=["parent"])
            self.assertEqual(device(self.parent, "status").status_code, 403)
            self.assertEqual(dispatch_chat_pushes(), 0)
            self.assertEqual(deliver.call_count, 2)
            self.assertFalse(jobs.exists())
            error = RuntimeError()
            error.response = type("Rejected", (), {"status_code": 503})()
            deliver.side_effect = error
            self.send(self.teacher, room)
            self.assertEqual([dispatch_chat_pushes() for _ in range(4)], [0, 0, 1, 0])
            self.assertFalse(jobs.exists())

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_student_only_sends_to_owner_but_can_still_read_staff_notices(self):
        from apps.core.models import Program

        manager = self.person("admin", "09")
        # This thread predates the policy. Even resubmitting its previous request must recheck access.
        old = self.open(self.student, self.assistant).json()["rooms"][0]
        self.assertNotIn("can_send", old)
        key = uuid4()
        self.assertEqual(self.send(self.student, old["id"], key=key).status_code, 201)
        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        contacts = self.api(self.student, "get", "contacts/", {"audience": "staff"}).json()["contacts"]
        self.assertEqual([c["member_id"] for c in contacts], [self.owner.pk])
        self.assertFalse(self.api(self.student, "get", "contacts/", {"q": manager.user.name}).json()["contacts"])
        self.assertEqual(self.open(self.student, self.owner, manager).status_code, 404)
        self.assertEqual(ReviewChatRoom.objects.count(), 1)
        for sender in (manager, self.assistant, self.teacher):
            self.assertEqual(self.open(self.student, sender).status_code, 404)
            room = self.open(sender, self.student).json()["rooms"][0]["id"]
            sent = self.send(sender, room, "notice").json()
            row = self.rooms(self.student)[room]
            self.assertIs(row["can_send"], False)
            self.assertEqual(row["unread_count"], 1)
            history = self.api(self.student, "get", f"rooms/{room}/messages/").json()["messages"]
            self.assertEqual(history[-1]["id"], sent["id"])
            self.assertEqual(self.api(self.student, "post", f"rooms/{room}/read/", {"message_id": sent["id"]}).status_code, 200)
            self.assertEqual(self.rooms(self.student)[room]["unread_count"], 0)
            self.assertEqual(self.send(self.student, room, key=key).status_code, 403)
            self.assertEqual(self.send(self.student, room, "new").status_code, 403)
            self.assertEqual(self.rooms(sender)[room]["last_message"]["id"], sent["id"])
        room = self.open(self.student, self.owner).json()["rooms"][0]
        self.assertIs(room["can_send"], True)
        self.assertIs(self.rooms(self.student)[room["id"]]["can_send"], True)
        sent = self.send(self.student, room["id"], "question")
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(self.rooms(self.owner)[room["id"]]["last_message"]["id"], sent.json()["id"])
        self.assertEqual(self.send(self.owner, room["id"], "answer").status_code, 201)
        self.assertEqual(self.rooms(self.student)[room["id"]]["last_message"]["body"], "answer")
        apps.get_model("community", "CommunityUserBlock").objects.create(
            tenant=self.tenant, user=self.student.user, blocked_by=self.owner.user)
        self.assertIs(self.rooms(self.student)[room["id"]]["can_send"], False)
        self.assertEqual(self.send(self.student, room["id"]).status_code, 403)

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_groups_deliver_notices_and_reads_without_student_writes(self):
        from apps.core.models import Program

        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        for key in (f"section-{self.section.pk}", f"lecture-{self.lecture.pk}"):
            self.assertIs(self.rooms(self.student)[key]["can_send"], False)
            self.assertEqual(self.send(self.student, key).status_code, 403)
            self.assertFalse(ReviewChatRoom.objects.filter(tenant=self.tenant, key=key).exists())
            message = self.send(self.assistant, key, "notice").json()
            self.assertEqual(self.rooms(self.student)[key]["unread_count"], 1)
            self.assertEqual(self.send(self.student, key).status_code, 403)
            history = self.api(self.student, "get", f"rooms/{key}/messages/").json()["messages"]
            self.assertEqual([row["id"] for row in history], [message["id"]])
            read = self.api(self.student, "post", f"rooms/{key}/read/", {"message_id": message["id"]})
            self.assertEqual(read.status_code, 200)
            self.assertEqual(self.rooms(self.student)[key]["unread_count"], 0)

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_owner_ambiguity_role_change_and_recovery(self):
        from apps.core.models import Program

        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        self.person("owner", "10", self.other)
        room = self.open(self.student, self.owner).json()["rooms"][0]["id"]
        another = self.person("owner", "11")
        self.assertEqual(self.api(self.student, "get", "contacts/").json()["contacts"], [])
        self.assertEqual(self.open(self.student, self.owner).status_code, 404)
        self.assertIs(self.rooms(self.student)[room]["can_send"], False)
        self.assertEqual(self.send(self.student, room).status_code, 403)
        another.user.is_active = False
        another.user.save(update_fields=["is_active"])
        self.assertEqual(self.send(self.student, room).status_code, 201)
        self.owner.role = "admin"
        self.owner.save(update_fields=["role"])
        self.assertEqual(self.api(self.student, "get", "contacts/").json()["contacts"], [])
        self.assertEqual(self.send(self.student, room).status_code, 403)
        self.assertEqual(self.send(self.owner, room, "notice").status_code, 201)
        self.assertEqual(self.rooms(self.student)[room]["last_message"]["body"], "notice")
        self.assertIs(self.rooms(self.student)[room]["can_send"], False)
        self.assertEqual(ReviewChatMessage.objects.count(), 2)

    def enable_student_chat_settings(self):
        self.tenant.program.feature_flags = {"jsw_academy": True}
        self.tenant.program.save(update_fields=["feature_flags"])
        return apps.get_model("staffs", "Staff").objects.create(
            tenant=self.tenant, user=self.assistant.user, name="QA assistant")

    def save_settings(self, *members, version=0, groups=False, actor=None):
        return self.api(actor or self.owner, "put", "settings/", {
            "version": version, "allow_group_messages": groups, "additional_member_ids": [m.pk for m in members],
        })

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_owner_changes_student_contacts_and_groups_independently(self):
        self.assertEqual(self.api(self.owner, "get", "settings/").status_code, 404)
        self.assertEqual(self.save_settings(groups=True).status_code, 404)
        self.assertTrue(all("can_send" not in item for item in self.api(
            self.student, "get", "contacts/").json()["contacts"]))
        self.enable_student_chat_settings()
        initial = self.api(self.owner, "get", "settings/").json()
        self.assertEqual(initial, {
            "version": 0, "allow_group_messages": False, "additional_member_ids": [],
            "staff": [{"member_id": self.assistant.pk, "role": "staff", "name": "QA assistant"}],
        })
        direct = self.open(self.assistant, self.student).json()["rooms"][0]["id"]
        self.assertFalse(self.rooms(self.student)[direct]["can_send"])
        changed = self.save_settings(self.assistant)
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json(), {**initial, "version": 1, "additional_member_ids": [self.assistant.pk]})
        self.assertEqual(self.api(self.owner, "get", "settings/").json(), changed.json())
        self.assertEqual(self.save_settings(self.assistant, version=1).json(), changed.json())
        self.assertEqual(self.save_settings(groups=True).status_code, 409)
        self.assertEqual(self.api(self.owner, "get", "settings/").json(), changed.json())
        contacts = self.api(self.student, "get", "contacts/").json()["contacts"]
        self.assertEqual({r["member_id"] for r in contacts}, {self.owner.pk, self.assistant.pk})
        self.assertTrue(all(r["can_send"] for r in contacts))
        self.assertEqual(self.open(self.student, self.assistant).json()["rooms"][0]["id"], direct)
        self.assertEqual(self.open(self.student, self.teacher).status_code, 404)
        self.assertTrue(self.rooms(self.student)[direct]["can_send"])
        sent = self.send(self.student, direct)
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(self.rooms(self.assistant)[direct]["last_message"]["id"], sent.json()["id"])
        section, lecture = f"section-{self.section.pk}", f"lecture-{self.lecture.pk}"
        self.assertEqual(self.send(self.student, section).status_code, 403)
        self.assertEqual(self.save_settings(version=1, groups=True).json(), {
            **initial, "version": 2, "allow_group_messages": True})
        self.assertFalse(self.rooms(self.student)[direct]["can_send"])
        self.assertEqual(self.send(self.student, direct).status_code, 403)
        self.assertEqual(self.open(self.student, self.assistant).status_code, 404)
        self.assertEqual(self.rooms(self.student)[direct]["last_message"]["id"], sent.json()["id"])
        for group in (section, lecture):
            self.assertTrue(self.rooms(self.student)[group]["can_send"])
            self.assertEqual(self.send(self.student, group).status_code, 201)
        self.assertEqual(self.send(self.peer, section).status_code, 404)
        self.assertEqual(self.send(self.third, lecture).status_code, 404)
        self.assertEqual(self.save_settings(version=2).json(), {**initial, "version": 3})
        self.assertEqual(self.send(self.student, section).status_code, 403)
        self.assertEqual(self.send(self.student, lecture).status_code, 403)

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_settings_protect_scope_and_private_values(self):
        staff = self.enable_student_chat_settings()
        manager = self.person("admin", "09")
        other_owner = self.person("owner", "10", self.other)
        self.assertEqual(self.api(other_owner, "get", "settings/", host="qa-chat.example.test").status_code, 404)
        for outsider in (self.student, self.assistant, self.teacher, manager, other_owner):
            self.assertEqual(self.api(outsider, "get", "settings/").status_code, 403)
            self.assertEqual(self.save_settings(groups=True, actor=outsider).status_code, 403)
        for invalid in (self.owner, self.foreign, self.peer, self.teacher):
            self.assertEqual(self.save_settings(self.assistant, invalid).status_code, 400)
        self.assertEqual(self.save_settings(self.assistant, self.assistant).status_code, 400)
        valid = {"version": 0, "additional_member_ids": [], "allow_group_messages": False}
        for malformed in ({"version": True}, {"allow_group_messages": "true"}, {"additional_member_ids": [True]},
                          {"staff": []}, {"additional_member_ids": [0]}):
            self.assertEqual(self.api(self.owner, "put", "settings/", {**valid, **malformed}).status_code, 400)
        saved = self.save_settings(self.assistant, groups=True).json()
        self.assertEqual(saved["version"], 1)
        public = APIClient()
        path = "/api/v1/core/program/"
        before = public.get(path, secure=True, HTTP_HOST=HOST)
        self.assertEqual(before.status_code, 200)
        for key in ("student_message_policy", "staff_links", "additional_member_ids", "allow_group_messages"):
            self.assertNotIn(key, before.content.decode())
        public.force_authenticate(self.assistant.user)
        self.assertEqual(public.patch(path, {"student_message_policy": {}}, format="json",
                                      secure=True, HTTP_HOST=HOST).status_code, 200)
        self.assertEqual(self.api(self.owner, "get", "settings/").json(), saved)
        staff.is_active = False
        staff.save(update_fields=["is_active"])
        self.assertEqual(self.api(self.owner, "get", "settings/").json()["staff"], [])
        self.assertEqual(self.save_settings(self.assistant, version=1).status_code, 400)

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_revoked_staff_link_and_ambiguous_owner_close_writes_immediately(self):
        staff = self.enable_student_chat_settings()
        self.assertEqual(self.save_settings(self.assistant, groups=True).status_code, 200)
        room = self.open(self.student, self.assistant).json()["rooms"][0]["id"]
        self.assertEqual(self.send(self.student, room).status_code, 201)
        self.assistant.is_active = False
        self.assistant.save(update_fields=["is_active"])
        self.assertEqual(self.send(self.student, room).status_code, 404)
        self.assistant.is_active = True
        self.assistant.save(update_fields=["is_active"])
        staff.is_active = False
        staff.save(update_fields=["is_active"])
        self.assertEqual(self.send(self.student, room).status_code, 403)
        staff.user = None
        staff.save(update_fields=["user"])
        apps.get_model("staffs", "Staff").objects.create(
            tenant=self.tenant, user=self.assistant.user, name="QA new staff link")
        self.assertEqual(self.send(self.student, room).status_code, 403)
        self.assertEqual(self.api(self.owner, "get", "settings/").json()["additional_member_ids"], [])
        self.assertEqual(self.save_settings(self.assistant, version=1, groups=True).status_code, 200)
        another = self.person("owner", "12")
        self.assertEqual(self.api(self.owner, "get", "settings/").status_code, 403)
        self.assertEqual(self.save_settings(version=2, actor=another).status_code, 403)
        self.assertEqual(self.send(self.student, room).status_code, 403)
        self.assertEqual(self.send(self.student, f"lecture-{self.lecture.pk}").status_code, 403)
        self.owner.role = "admin"
        self.owner.save(update_fields=["role"])
        settings = self.api(another, "get", "settings/").json()
        self.assertFalse(settings["allow_group_messages"])
        self.assertEqual(settings["additional_member_ids"], [])
        self.assertEqual(self.send(self.student, room).status_code, 403)
        self.assertEqual(self.open(self.student, another).status_code, 200)

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_jsw_staff_and_student_policy_queries_do_not_grow_per_selected_member(self):
        from apps.domains.community.services.review_chat import contacts, list_rooms
        from apps.domains.community.services.review_chat_policy import chat_settings

        self.enable_student_chat_settings()

        def read_counts(members):
            with CaptureQueriesContext(connection) as admin:
                settings = chat_settings(self.owner)
            with CaptureQueriesContext(connection) as student:
                rows = contacts(self.student, {})["contacts"]
                rooms = list_rooms(self.student)
            self.assertEqual(len(settings["additional_member_ids"]), len(members))
            self.assertEqual(len(rows), len(members) + 1)
            self.assertEqual(sum(room["can_send"] for room in rooms), len(members))
            return len(admin), len(student)

        members = [self.assistant]
        self.assertEqual(self.save_settings(*members).status_code, 200)
        self.assertEqual(self.open(self.student, *members).status_code, 200)
        initial = read_counts(members)
        for number in range(20, 40):
            peer = self.person("staff", str(number))
            apps.get_model("staffs", "Staff").objects.create(tenant=self.tenant, user=peer.user, name=peer.user.name)
            members.append(peer)
        self.assertEqual(self.save_settings(*members, version=1).status_code, 200)
        self.assertEqual(self.open(self.student, *members).status_code, 200)
        self.assertEqual(read_counts(members), initial)

    def test_private_round_trip_unread_idempotency_and_staff_privacy(self):
        response = self.open(self.student, self.teacher)
        self.assertEqual(response.status_code, 200, response.content)
        room = response.json()["rooms"][0]["id"]
        token = uuid4()
        first = self.send(self.student, room, key=token)
        self.assertEqual(first.status_code, 201, first.content)
        mid = first.json()["id"]
        self.assertEqual(self.send(self.student, room, key=token).json()["id"], mid)
        self.assertEqual(self.send(self.student, room, "changed", token).status_code, 409)
        self.assertEqual(self.send(self.student, room, " ").status_code, 400)
        self.assertEqual(ReviewChatMessage.objects.count(), 1)
        self.assertTrue(self.rooms(self.student)[room]["last_message"]["mine"])
        self.assertEqual(self.rooms(self.student)[room]["unread_count"], 0)
        row = self.rooms(self.teacher)[room]
        self.assertEqual(row["unread_count"], 1)
        self.assertFalse(row["last_message"]["mine"])
        for outsider in (self.owner, self.assistant, self.peer, self.foreign):
            if outsider != self.foreign:
                self.assertNotIn(room, self.rooms(outsider))
            self.assertIn(self.api(outsider, "get", f"rooms/{room}/messages/").status_code, [403, 404])
            self.assertIn(self.send(outsider, room).status_code, [403, 404])
            self.assertIn(self.api(outsider, "post", f"rooms/{room}/read/", {"message_id": mid}).status_code, [403, 404])
        self.assertEqual(self.api(self.teacher, "get", f"rooms/{room}/messages/").json()["messages"][0]["body"], "QA message")
        self.assertEqual(self.rooms(self.teacher)[room]["unread_count"], 1)
        self.assertEqual(self.api(self.teacher, "post", f"rooms/{room}/read/", {"message_id": mid}).json()["last_read_id"], mid)
        self.assertEqual(self.rooms(self.teacher)[room]["unread_count"], 0)
        reply = self.send(self.teacher, room, "QA reply")
        self.assertEqual(reply.status_code, 201)
        self.assertEqual(self.rooms(self.student)[room]["unread_count"], 1)
        self.assertEqual(self.open(self.teacher, self.student).json()["rooms"][0]["id"], room)

    def test_enrolled_lecture_section_staff_room_and_membership_revocation(self):
        lecture, section = f"lecture-{self.lecture.pk}", f"section-{self.section.pk}"
        self.assertEqual(set(self.rooms(self.student)), {lecture, section})
        self.assertEqual(set(self.rooms(self.peer)), {lecture})
        self.assertEqual(self.rooms(self.third), {})
        self.assertEqual(ReviewChatRoom.objects.count(), 0)
        self.assertEqual(self.send(self.student, section).status_code, 201)
        self.assertEqual(self.send(self.peer, section).status_code, 404)
        self.assertEqual(self.send(self.third, lecture).status_code, 404)
        self.assertEqual(self.send(self.student, "staff").status_code, 404)
        self.assertEqual(self.send(self.student, lecture).status_code, 201)
        self.assertEqual(self.rooms(self.peer)[lecture]["unread_count"], 1)
        self.assertEqual(self.send(self.assistant, "staff").status_code, 201)
        self.assertEqual(self.rooms(self.teacher)["staff"]["unread_count"], 1)
        team_dm = self.open(self.assistant, self.teacher).json()["rooms"][0]["id"]
        self.assertNotIn(team_dm, self.rooms(self.owner))
        self.enrolled.status = "INACTIVE"
        self.enrolled.save(update_fields=["status"])
        self.assertEqual(self.rooms(self.student), {})
        self.assertEqual(self.api(self.student, "get", f"rooms/{section}/messages/").status_code, 404)
        self.assertEqual(self.send(self.student, lecture).status_code, 404)
        self.assistant.is_active = False
        self.assistant.save(update_fields=["is_active"])
        self.assertEqual(self.api(self.assistant, "get", "rooms/").status_code, 403)
        self.assertNotIn(team_dm, self.rooms(self.teacher))

    def test_contacts_bulk_creation_scope_and_runtime_boundary(self):
        url = "contacts/"
        rows = self.api(self.teacher, "get", url, {"audience": "student", "lecture_id": self.lecture.pk}).json()["contacts"]
        self.assertEqual({r["member_id"] for r in rows}, {self.student.pk, self.peer.pk})
        self.assertEqual(self.api(self.student, "get", url, {"audience": "student"}).json()["contacts"], [])
        names = self.api(self.student, "get", url, {"q": "QA 02", "audience": "staff"}).json()["contacts"]
        self.assertEqual([r["member_id"] for r in names], [self.teacher.pk])
        self.assertEqual(self.open(self.owner, self.student, self.foreign).status_code, 404)
        self.assertEqual(ReviewChatRoom.objects.count(), 0)
        rooms = self.open(self.owner, self.peer, self.student).json()["rooms"]
        self.assertEqual([r["title"] for r in rooms], [self.peer.user.student_profile.name, self.student.user.student_profile.name])
        self.assertEqual(len(self.open(self.owner, self.student, self.peer).json()["rooms"]), 2)
        self.assertEqual(ReviewChatRoom.objects.count(), 2)
        self.assertEqual(self.open(self.student, self.peer).status_code, 404)
        self.assertEqual(self.open(self.owner, self.student, self.student).status_code, 400)
        self.assertEqual(self.api(self.parent, "get", "rooms/").status_code, 403)
        self.assertIn(self.api(self.teacher, "get", "rooms/", host="qa-chat.example.test").status_code, (403, 404))
        foreign = self.api(self.foreign, "get", "rooms/", host="qa-chat.example.test")
        self.assertEqual(foreign.status_code, 200)
        self.assertFalse({row["id"] for row in foreign.json()["rooms"]} & {room["id"] for room in rooms})
        self.tenant.program.is_active = False
        self.tenant.program.save(update_fields=["is_active"])
        self.assertEqual(self.api(self.teacher, "get", "rooms/").status_code, 404)

    def test_history_paging_and_monotonic_per_member_cursor(self):
        room_id = self.open(self.teacher, self.student).json()["rooms"][0]["id"]
        room = ReviewChatRoom.objects.get(key=room_id)
        ReviewChatMessage.objects.bulk_create([
            ReviewChatMessage(room=room, sender=self.teacher, body="QA", client_id=uuid4()) for _ in range(52)
        ])
        path = f"rooms/{room_id}/"
        latest = self.api(self.student, "get", path + "messages/").json()
        self.assertTrue(latest["has_more"])
        ids = [m["id"] for m in latest["messages"]]
        self.assertEqual(len(ids), 50)
        self.assertEqual(ids, sorted(ids))
        older = self.api(self.student, "get", path + "messages/", {"before": ids[0]}).json()
        self.assertFalse(older["has_more"])
        self.assertEqual(len(older["messages"]), 2)
        for num in (ids[-1], ids[0]):
            response = self.api(self.student, "post", path + "read/", {"message_id": num})
            self.assertEqual(response.json()["last_read_id"], ids[-1])
        self.assertEqual(self.rooms(self.student)[room_id]["unread_count"], 0)
        other_message = self.send(self.assistant, "staff").json()["id"]
        self.assertEqual(self.api(self.student, "post", path + "read/", {"message_id": other_message}).status_code, 404)

    def test_student_purge_preserves_group_peers_and_other_memberships(self):
        student_profile = self.student.user.student_profile
        shared = TenantMembership.ensure_active(tenant=self.other, user=self.student.user, role="teacher")
        unrelated = ReviewChatRoom.objects.create(tenant=self.other, key="staff")
        preserved = ReviewChatMessage.objects.create(room=unrelated, sender=shared, client_id=uuid4(), body="QA other")
        direct = self.open(self.student, self.teacher).json()["rooms"][0]["id"]
        group = f"lecture-{self.lecture.pk}"
        self.send(self.teacher, direct)
        self.send(self.student, group)
        section_key = f"section-{self.section.pk}"
        self.send(self.student, section_key)
        peer_post = self.send(self.peer, group).json()["id"]
        self.api(self.student, "post", f"rooms/{group}/read/", {"message_id": peer_post})
        soft_delete_student(student_profile, tenant=self.tenant)
        bad = ReviewChatMessage.objects.create(room=unrelated, sender=self.student, client_id=uuid4(), body="QA mismatch")
        with self.assertRaisesMessage(ValueError, "대화와 학생 멤버십"):
            permanently_delete_students(tenant=self.tenant, student_ids=[student_profile.pk])
        self.assertTrue(ReviewChatRoom.objects.filter(key=direct).exists())
        bad.delete()
        permanently_delete_students(tenant=self.tenant, student_ids=[student_profile.pk])
        self.assertFalse(TenantMembership.objects.filter(pk=self.student.pk).exists())
        self.assertFalse(ReviewChatRoom.objects.filter(key=direct).exists())
        self.assertFalse(ReviewChatRoom.objects.filter(key=section_key).exists())
        self.assertEqual(set(ReviewChatMessage.objects.values_list("pk", flat=True)), {peer_post, preserved.pk})

    def test_owned_academy_removal_cascades_but_scope_removal_preserves_discussions(self):
        lecture = apps.get_model("lectures", "Lecture").objects.create(tenant=self.other, title="QA", name="QA")
        section = apps.get_model("lectures", "Section").objects.create(
            tenant=self.other, lecture=lecture, label="QA", day_of_week=2, start_time="09:00",
        )
        room = ReviewChatRoom.objects.create(tenant=self.other, section=section, key=f"section-{section.pk}")
        ReviewChatMessage.objects.create(room=room, sender=self.foreign, body="QA", client_id=uuid4())
        kept = self.send(self.teacher, "staff").json()["id"]
        with self.assertRaises(RestrictedError):
            section.delete()
        with self.assertRaises(RestrictedError):
            lecture.delete()
        self.other.delete()
        self.assertEqual(list(ReviewChatMessage.objects.values_list("pk", flat=True)), [kept])

    def test_parent_can_only_contact_staff_and_loses_access_after_last_child_unlinked(self):
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=self.parent.user, name="QA parent", phone="01000007123")
        for child in (self.student, self.peer):
            profile = child.user.student_profile
            profile.parent = parent
            profile.save(update_fields=["parent"])
        self.assertEqual(self.rooms(self.parent), {})
        self.assertEqual(self.open(self.parent, self.student).status_code, 404)
        self.assertEqual(self.open(self.student, self.parent).status_code, 404)
        self.assertEqual(self.send(self.parent, f"lecture-{self.lecture.pk}").status_code, 404)
        self.assertEqual(self.send(self.parent, "staff").status_code, 404)
        audience = {"audience": "parent", "lecture_id": self.lecture.id}
        self.assertEqual(self.api(self.student, "get", "contacts/", audience).json()["contacts"], [])
        rows = self.api(self.teacher, "get", "contacts/", audience).json()["contacts"]
        self.assertEqual([r["member_id"] for r in rows], [self.parent.pk])
        room = self.open(self.parent, self.teacher).json()["rooms"][0]["id"]
        self.assertEqual(self.send(self.parent, room).status_code, 201)
        self.assertEqual(self.send(self.teacher, room).status_code, 201)
        self.assertEqual(self.rooms(self.parent)[room]["unread_count"], 1)
        self.assertNotIn(room, self.rooms(self.owner))
        self.assertNotIn(room, self.rooms(self.peer))
        apps.get_model("community", "CommunityUserBlock").objects.create(
            tenant=self.tenant, user=self.parent.user, blocked_by=self.owner.user)
        self.assertEqual(self.send(self.parent, room).status_code, 403)
        parent.students.update(parent=None)
        self.assertEqual(self.api(self.parent, "get", "rooms/").status_code, 403)
        self.assertNotIn(room, self.rooms(self.teacher))
        self.assertEqual(self.send(self.teacher, room).status_code, 404)


class ChatSettingsConcurrencyTests(TransactionTestCase):
    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_only_one_owner_save_can_commit_the_same_version(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row-lock contract")
        import threading

        from apps.domains.community.services.review_chat_policy import ChatSettingsConflict, chat_settings

        tenant = Tenant.objects.create(code="qa-chat-race", name="QA", is_active=True)
        tenant.program.feature_flags = {"jsw_academy": True}
        tenant.program.save(update_fields=["feature_flags"])
        owner = ReviewChatTests.person("owner", "70", tenant)
        assistant = ReviewChatTests.person("staff", "71", tenant)
        apps.get_model("staffs", "Staff").objects.create(tenant=tenant, user=assistant.user, name="QA staff")
        barrier = threading.Barrier(2, timeout=10)
        outcomes = []

        def write(groups):
            close_old_connections()
            try:
                actor = TenantMembership.objects.select_related("tenant").get(pk=owner.pk)
                barrier.wait()
                saved = chat_settings(actor, {
                    "version": 0, "allow_group_messages": groups,
                    "additional_member_ids": [] if groups else [assistant.pk],
                })
                outcomes.append(saved)
            except ChatSettingsConflict:
                outcomes.append("conflict")
            except Exception as exc:
                outcomes.append(type(exc).__name__)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=write, args=(groups,)) for groups in (True, False)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        current = chat_settings(owner)
        self.assertEqual(current["version"], 1)
        self.assertCountEqual(outcomes, ["conflict", current])
