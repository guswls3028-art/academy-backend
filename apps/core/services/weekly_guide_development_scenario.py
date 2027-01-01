"""Exact API and real isolated SQS worker smoke for ordinary parent reports and attendance alerts."""

import re
from datetime import datetime, time, timedelta
from unittest.mock import patch

import requests
from django.db import transaction
from django.utils import timezone

from apps.core.models import TenantMembership
from apps.core.services.password import change_password
from apps.core.services.clinic_notice_development_scenario import _login
from apps.core.services.development_qa_weekly_receipts import ORIGINS
from apps.core.services.enrollment_notice_development_scenario import (
    cache_state,
    check_mock,
    owner_id,
    require,
    setup_seal,
)
from apps.core.services.wrong_note_development_scenario import api, poll
from apps.domains.attendance.models import Attendance, ClassAttendanceAlertDelivery
from apps.support.attendance import class_alerts
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import Exam
from apps.domains.lectures.models import Session
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.messaging.scheduled import process_due_notifications
from apps.domains.parents.services import ensure_parent_account_for_student
from apps.domains.results.models import Result
from apps.domains.results.services.weekly_guide import COMMON_FIELDS
from apps.domains.results.services.weekly_guide_access import weekly_guide_enabled
from apps.shared.utils.pii import mask_phone


def worker_receipts(tenant, boxes, *, rejected=False):
    keys = [box.business_idempotency_key for box in boxes]
    query = NotificationLog.objects.filter(
        tenant_id=owner_id(), source_tenant=tenant, business_idempotency_key__in=keys
    )
    expected = "failed" if rejected else "sent"
    rows = poll(
        lambda: list(
            query.values(
                "id",
                "status",
                "success",
                "sqs_message_id",
                "provider_message_id",
                "failure_reason",
                "notification_type",
                "target_id",
            )
        ),
        lambda logs: len(logs) == len(boxes) and all(row["status"] == expected for row in logs),
        lambda logs: any(row["status"] in {"sent", "failed", "ambiguous"} - {expected} for row in logs),
        "Guide isolated worker receipts",
        180,
    )
    for row in rows:
        if rejected:
            require(
                not row["success"]
                and row["failure_reason"] == "recipient_contact_changed"
                and not row["provider_message_id"],
                "Expected a pre-provider contact rejection.",
            )
        else:
            require(
                row["success"] and re.fullmatch(r"mock-[0-9a-f]{12}", row["provider_message_id"]),
                "Missing mock-provider acceptance.",
            )
        require(row["sqs_message_id"], "Missing worker message identity.")
    return rows


@transaction.atomic
def check_shared_exam_preview(tenant, session, enrollment, actor):
    from rest_framework.test import APIRequestFactory, force_authenticate
    from apps.domains.results.views.weekly_guide import WeeklyGuidePreviewView

    # The API view uses the same transaction so a stopped check cannot orphan synthetic Result rows.
    later = Session.objects.get(lecture=session.lecture, order=2)
    later.date = session.date + timedelta(weeks=1)
    later.save(update_fields=["date"])
    exam = Exam.objects.create(tenant=tenant, title="공유 시험 검증")
    exam.sessions.add(session, later)
    Result.objects.create(target_type="exam", target_id=exam.pk, enrollment=enrollment, total_score=80, max_score=100)
    request = APIRequestFactory().post("/", {"enrollment_ids": [enrollment.pk]}, format="json")
    request.tenant = tenant
    force_authenticate(request, user=actor)
    response = WeeklyGuidePreviewView.as_view()(request, session_id=later.pk)
    earlier_week = session.date - timedelta(days=session.date.weekday())
    later_week = earlier_week + timedelta(weeks=1)
    expected = f"{earlier_week.month}/{earlier_week.day} 80% / {later_week.month}/{later_week.day} 미기록"
    require(
        response.status_code == 200
        and response.data["eligible_count"] == 1
        and expected in response.data["recipients"][0]["body"],
        "A shared exam must contribute a single score on the first applicable teaching date.",
    )
    transaction.set_rollback(True)


@transaction.atomic
def check_student_reminder(tenant, session, enrollment, actor):
    """Use this sealed fixture and the API image. Never contact a push service."""
    from base64 import b64encode, urlsafe_b64encode
    from uuid import uuid4

    from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    from requests import Response
    from django.test import override_settings
    from django.urls import resolve
    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.domains.community.models import CommunityNotification
    from apps.domains.exams.models import AnswerKey, ExamEnrollment, ExamOnlineAccess, ExamQuestion, Sheet
    from apps.domains.surveys.models import Survey, SurveyRecipient
    from apps.domains.homework.models import HomeworkAssignment
    from apps.domains.homework_results.models import Homework
    from apps.domains.teacher_app.models import StudentReminder
    from apps.domains.teacher_app.push.reminder_dispatch import _run_one

    factory = APIRequestFactory()

    def call(method, user, path, body=None):
        request = getattr(factory, method)(path, data=body, format="json")
        request.tenant = tenant
        force_authenticate(request, user=user)
        match = resolve(path.split("?", 1)[0])
        response = match.func(request, **match.kwargs)
        expected = (200, 201) if path.endswith("/messages/") else (200,)
        require(response.status_code in expected, "Student reminder API failed.")
        return response.data

    homework = Homework.objects.create(tenant=tenant, session=session, title="푸시 확인용 과제")
    HomeworkAssignment.objects.create(tenant=tenant, session=session, homework=homework, enrollment=enrollment)
    point = generate_private_key(SECP256R1()).public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    device = {
        "endpoint": "https://web.push.apple.com/qa-" + uuid4().hex,
        "p256dh_key": b64encode(point).decode(),
        "auth_key": b64encode(bytes(16)).decode(),
    }
    student = enrollment.student.user
    exam = Exam.objects.create(tenant=tenant, title="푸시 확인용 시험", choice_question_count=1)
    sheet = Sheet.objects.create(exam=exam, total_questions=1, choice_count=1)
    question = ExamQuestion.objects.create(sheet=sheet, number=1, score=100, question_kind="choice")
    AnswerKey.objects.create(exam=exam, answers={str(question.pk): "1"})
    exam.sessions.add(session)
    ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
    survey = Survey.objects.create(tenant=tenant, title="푸시 확인용 설문", status=Survey.Status.OPEN)
    SurveyRecipient.objects.create(tenant=tenant, survey=survey, student=enrollment.student)
    CommunityNotification.objects.create(
        tenant=tenant, recipient=student, kind=CommunityNotification.KIND_SCHOOL_REPORT_REQUEST,
        payload={"academic_year": 2026, "semester": 1, "exam_round": "second"},
    )
    targets = (
        f"homework/{homework.pk}/", f"exam/{exam.pk}/", f"survey/{survey.pk}/",
        "school-report/?academic_year=2026&semester=1&exam_round=second",
    )
    signing_key = generate_private_key(SECP256R1())
    private = signing_key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    public = signing_key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    response = Response()
    response.status_code = 201
    # Exercise the packaged encryption and signing libraries. Stop at HTTP transport.
    with override_settings(
        STUDENT_VAPID_PRIVATE_KEY=urlsafe_b64encode(private).decode().rstrip("="),
        STUDENT_VAPID_PUBLIC_KEY=urlsafe_b64encode(public).decode().rstrip("="),
        VAPID_CONTACT_EMAIL="qa@example.invalid",
    ), patch("requests.sessions.Session.send", return_value=response) as provider:
        require(not call("post", student, "/api/v1/student/push/status/", device)["subscribed"],
                "Unexpected synthetic subscription.")
        call("post", student, "/api/v1/student/push/subscribe/", device)
        require(call("post", student, "/api/v1/student/push/status/", device)["subscribed"],
                "Synthetic subscription not saved.")
        for number, target in enumerate(targets, start=1):
            path = "/api/v1/teacher-app/push/" + target
            selected = number <= 2
            if selected:
                preview = call("get", actor, path + "?preview=1")
                require([person["student_id"] for person in preview["candidates"]] == [enrollment.student_id],
                        "Synthetic selection preview does not match.")
            saved = call("put", actor, path + ("selection/" if selected else ""), {
                "send_at": (timezone.now() + timedelta(hours=1)).isoformat(), "expected_id": None,
                "expected_state": "none",
                **({"selected_student_ids": [enrollment.student_id]} if selected else {}),
            })
            require(saved["state"] == "scheduled", "Synthetic reminder not scheduled.")
            pk = saved["id"]
            StudentReminder.objects.filter(tenant=tenant, pk=pk).update(send_at=timezone.now() - timedelta(seconds=1))
            for _ in range(2):
                _run_one(pk, float("inf"))
            result = call("get", actor, path)
            require(provider.call_count == number and result["accepted"] == 1 and result["state"] == "finished",
                    "Synthetic reminder acceptance or replay failed.")
            prepared = provider.call_args.args[0]
            require(
                prepared.url == device["endpoint"]
                and prepared.headers.get("Content-Encoding") == "aes128gcm"
                and prepared.headers.get("Authorization", "").startswith("vapid ")
                and bool(prepared.body),
                "Expected one signed encrypted browser notification.",
            )
        path = f"/api/v1/teacher-app/push/exam/{exam.pk}/"
        last = call("get", actor, path)
        saved = call("put", actor, path + "selection/", {
            "send_at": (timezone.now() + timedelta(hours=2)).isoformat(),
            "expected_id": last["id"], "expected_state": last["state"],
            "selected_student_ids": [enrollment.student_id],
        })
        ExamOnlineAccess.objects.create(
            exam=exam, student=enrollment.student, online_allowed=False, attempt_number=1,
        )
        StudentReminder.objects.filter(pk=saved["id"]).update(send_at=timezone.now() - timedelta(seconds=1))
        _run_one(saved["id"], float("inf"))
        require(provider.call_count == len(targets) and call("get", actor, path)["accepted"] == 0,
                "An in-person-only student received a push.")
        # Sealed, rolled back fixture. Never drain another development tenant's queue.
        from apps.core.models import Program, TenantMembership
        from apps.core.services.jsw_academy import jsw_enabled
        from apps.domains.teacher_app.models import ChatPushDelivery
        from apps.support.teacher_app.chat_push import dispatch_chat_pushes

        require(tenant.code.startswith("qa-"), "Unexpected chat notification fixture.")
        program = Program.objects.get(tenant=tenant, is_active=True)
        program.feature_flags = {**(program.feature_flags or {}), "jsw_academy": True}
        program.save(update_fields=["feature_flags"])
        require(jsw_enabled(tenant), "Chat notification fixture requires isolated development.")
        require(not call("post", student, "/api/v1/student/push/status/?chat=1", device)["subscribed"],
                "Learning opt-in enabled chat without consent.")
        call("post", student, "/api/v1/student/push/subscribe/?chat=1", device)
        member = TenantMembership.objects.get(tenant=tenant, user=student, is_active=True)
        chat = "/api/v1/community/review-chat/"
        direct = call("post", actor, chat + "direct/", {"member_ids": [member.pk]})["rooms"][0]["id"]
        message = {"client_id": str(uuid4()), "body": "합성 메시지"}
        path = f"{chat}rooms/{direct}/messages/"
        sent = call("post", actor, path, message)
        require(call("post", actor, path, message)["id"] == sent["id"], "Chat retry duplicated a message.")
        require(dispatch_chat_pushes(tenant_id=tenant.pk) == 0 and provider.call_count == len(targets) + 1
                and provider.call_args.args[0].url == device["endpoint"]
                and not ChatPushDelivery.objects.filter(device__tenant=tenant).exists(),
                "Synthetic chat notification not delivered exactly once.")

        def unread():
            rooms = call("get", student, chat + "rooms/")["rooms"]
            return next(row["unread_count"] for row in rooms if row["id"] == direct)

        require(unread() == 1, "Missing chat badge.")
        call("post", student, f"{chat}rooms/{direct}/read/", {"message_id": sent["id"]})
        require(unread() == 0, "Unread state did not persist.")
        call("post", student, "/api/v1/student/push/unsubscribe/", device)
        require(not call("post", student, "/api/v1/student/push/status/", device)["subscribed"],
                "Synthetic subscription was not removed.")
    transaction.set_rollback(True)


def check_attendance_progress(tenant, password, admin, employee, enrollment):
    """Use lesson two of the sealed two-student fixture, separate from alert deliveries."""
    lesson = Session.objects.get(lecture=enrollment.lecture, order=2)
    lesson.date = timezone.localdate()
    lesson.save(update_fields=["date"])
    row = Attendance.objects.create(tenant=tenant, session=lesson, enrollment=enrollment)
    path = f"lectures/attendance/{row.pk}/"
    day = lesson.date.isoformat()
    sessions = f"lectures/sessions/?lecture={lesson.lecture_id}&date={day}"

    # Another lesson can fall on the same day if the worker checks span midnight.
    def target(items):
        return [item for item in items if item["id"] == lesson.pk]

    other = Enrollment.objects.get(tenant=tenant, lecture_id=lesson.lecture_id, student__ps_number="QA-0002")
    fields = ("attendance_filled", "attendance_total", "attendance_unset",
              "attendance_roster_total", "attendance_roster_difference")
    roster = f"lectures/sessions/{lesson.pk}/attendance-roster/?date={day}"

    def marks():
        return list(Attendance.objects.filter(tenant=tenant, session=lesson).order_by("pk").values())

    def progress(filled, total, unset, roster_total, difference):
        before = marks()
        items = target(api(employee, "GET", sessions + "&include_progress=1"))
        require([tuple(item[key] for key in fields) for item in items]
                == [(filled, total, unset, roster_total, difference)], "Unexpected staff attendance progress.")
        detail = api(employee, "GET", roster)
        require((detail["session_id"], detail["date"]) == (lesson.pk, day), "Attendance roster scope mismatch.")
        require([(item["enrollment_id"], item["attendance_id"], item["schedule_id"]) for item in detail["unset"]]
                == ([(enrollment.pk, row.pk, schedule_id)] if unset else []), "Unexpected unset attendance rows.")
        require([(item["enrollment_id"], item["schedule_id"]) for item in detail["roster_difference"]]
                == ([(other.pk, None)] if difference else []), "Unexpected attendance roster difference.")
        require(marks() == before, "Reading attendance progress or the roster changed attendance rows.")

    before = marks()
    ordinary = target(api(admin, "GET", sessions))
    require(len(ordinary) == 1 and not any(key in ordinary[0] for key in fields) and marks() == before,
            "Ordinary session list unexpectedly included progress.")
    schedule_id = None
    progress(0, 2, 1, 1, 1)
    schedules = f"lectures/sessions/{lesson.pk}/schedules/"
    api(admin, "PUT", schedules, json={
        "version": api(admin, "GET", schedules)["version"],
        "schedules": [{"date": day, "label": "오전", "enrollment_ids": [enrollment.pk]}],
    })
    schedule_id = lesson.schedules.get(date=lesson.date).pk
    progress(0, 1, 1, 1, 0)
    point = api(admin, "POST", "lectures/attendance-qr/", 201, json={
        "kind": "class", "label": "출결 검증", "lecture_id": lesson.lecture_id,
    })
    with requests.Session() as student:
        require(_login(student, tenant, "ymath-qa-student-01", password) == enrollment.student.user_id,
                "Attendance fixture login mismatch.")
        token = {"token": point["token"]}
        def qr_statuses():
            choices = api(student, "POST", "student/attendance/qr/resolve/", json=token)["choices"]
            return [choice["status"] for choice in target(choices)]

        require(qr_statuses() == ["UNSET"], "QR roster mismatch.")
        for retry in (False, True):
            receipt = api(student, "POST", "student/attendance/qr/record/",
                          json={**token, "action": "check_in", "target_id": lesson.pk})
            require(receipt["already_recorded"] is retry, "QR repeat recorded twice.")
        progress(1, 1, 0, 1, 0)
        require(qr_statuses() == ["PRESENT"], "Student QR readback mismatch.")
        edit = {"status": "SECESSION", "secession_scope": "session", "memo": "차시 상담"}
        api(admin, "PATCH", path, 400, json=edit)
        progress(1, 1, 0, 1, 0)
        api(admin, "PATCH", path, json={**edit, "confirm_secession": True})
        saved = api(employee, "GET", path)
        require((saved["status"], saved["memo"]) == ("SECESSION", edit["memo"]), "Withdrawal memo missing.")
        progress(0, 0, 0, 0, 0)
        require(not qr_statuses(), "Withdrawn lesson offered by QR.")


def run(tenant, password, *, release, production_database):
    from apps.core.management.commands.verify_development_wrong_notes import check_boundary

    check_boundary(release, production_database)
    check_mock()
    require(
        setup_seal(tenant.code).target_tenant_id == tenant.pk != owner_id() and weekly_guide_enabled(tenant),
        "Expected sealed weekly report fixture.",
    )
    session = Session.objects.select_related("lecture").get(
        lecture__tenant=tenant, lecture__title="공통수학2 정규반", order=1
    )
    enrollments = list(
        Enrollment.objects.filter(
            tenant=tenant,
            lecture=session.lecture,
            status="ACTIVE",
            student__tenant=tenant,
            student__deleted_at__isnull=True,
        )
        .select_related("student")
        .order_by("student__ps_number")
    )
    require(
        [(e.student.ps_number, e.student.parent_phone) for e in enrollments]
        == [("QA-0001", "01099000001"), ("QA-0002", "01099000002")],
        "Unexpected synthetic guide roster.",
    )
    first, second = enrollments
    with transaction.atomic():
        parent = ensure_parent_account_for_student(
            tenant=tenant,
            parent_phone=first.student.parent_phone,
            student_name=first.student.name,
            initial_password=password,
        ).parent
        require(
            parent.tenant_id == tenant.pk and parent.user.tenant_id == tenant.pk and first.student.parent_id is None,
            "Guide synthetic parent link changed.",
        )
        change_password(parent.user, password)
        first.student.parent = parent
        first.student.save(update_fields=["parent"])
        session.date = timezone.localdate() + timedelta(days=1)
        session.save(update_fields=["date"])

    base = f"results/admin/sessions/{session.pk}/weekly-guide/"
    alerts = f"lectures/weekly-guide/{session.pk}/attendance/"
    published = f"results/me/weekly-guides/{session.pk}/"
    with requests.Session() as admin, requests.Session() as employee, requests.Session() as guardian:
        _login(admin, tenant, "ymath-qa-teacher", password)
        staff = api(
            admin,
            "POST",
            "staffs/",
            201,
            json={
                "role": "ASSISTANT",
                "username": "ymath-qa-staff-guide",
                "password": password,
                "name": "주간 안내 검증 직원",
                "phone": "01097009901",
            },
        )
        employee_id = _login(employee, tenant, "ymath-qa-staff-guide", password)
        membership = TenantMembership.objects.get(tenant=tenant, user_id=employee_id, is_active=True, role="staff")
        require(employee_id == staff["user"], "Guide staff login did not match the created assistant.")
        require(
            _login(guardian, tenant, first.student.parent_phone, password) == parent.user_id,
            "Guide guardian login did not match the linked parent.",
        )
        guardian.headers["X-Student-Id"] = str(first.student_id)
        api(guardian, "GET", published, 404)
        guardian.headers["X-Student-Id"] = str(second.student_id)
        api(guardian, "GET", published, 403)
        require(second.student.parent_id is None, "Guide synthetic second parent link changed.")
        second.student.parent = parent
        second.student.parent_phone = parent.phone
        second.student.save(update_fields=["parent", "parent_phone"])
        api(employee, "GET", base + "grants/", 403)
        api(admin, "PUT", base + "grants/", 410, json={"membership_id": membership.pk, "granted": False})
        check_shared_exam_preview(tenant, session, first, membership.user)
        check_student_reminder(tenant, session, first, membership.user)
        before = api(employee, "GET", base)
        common = dict.fromkeys(COMMON_FIELDS, "이번 주 학습 사항 " * 30)
        feedback = {first.pk: "첫째 개별 피드백", second.pk: "둘째 개별 피드백"}
        inputs = {
            "version": before["version"],
            "common": common,
            "students": [
                {
                    "enrollment_id": eid,
                    "completion_percent": 80,
                    "exam_feedback": note,
                    "dimensions": {"이해": 70},
                }
                for eid, note in feedback.items()
            ],
        }
        saved = api(employee, "PUT", base, json=inputs)
        require(api(employee, "GET", base) == saved, "Guide save/reload mismatch.")
        api(guardian, "GET", published, 404)
        preview = api(employee, "POST", base + "preview/", json={"enrollment_ids": list(feedback)})
        student_ids = {first.pk: first.student_id, second.pk: second.student_id}
        require(
            preview["eligible_count"] == len(feedback)
            and {r["enrollment_id"] for r in preview["recipients"]} == set(feedback)
            and all(
                f"/student/weekly-reports/{session.pk}?student={student_ids[r['enrollment_id']]}" in r["body"]
                and len(r["body"]) <= 1000
                for r in preview["recipients"]
            ),
            "Guide compact approved preview unavailable.",
        )
        for _ in range(2):
            require(
                api(employee, "POST", base + "confirm/", json={"token": preview["token"]})["accepted_count"] == 2,
                "Guide confirmation lost its receipt.",
            )
        for child, sibling in ((first, second), (second, first)):
            guardian.headers["X-Student-Id"] = str(child.student_id)
            report = api(guardian, "GET", published)
            require(
                report["student_id"] == child.student_id
                and feedback[child.pk] in report["body"]
                and feedback[sibling.pk] not in report["body"]
                and common["next_lesson"].strip() in report["body"],
                "Guardian could not read the selected child's complete, distinct report.",
            )
        rule = api(admin, "PUT", alerts, json={"enabled": True, "default_time": "09:00", "version": 0})
        require(rule["enabled"] and rule["due_at"], "Scheduled attendance time missing.")
        Attendance.objects.create(tenant=tenant, session=session, enrollment=first, status="PRESENT")
        manual = api(employee, "POST", alerts + "preview/", json={})
        require(manual["eligible_count"] == 1, "Manual guide attendance recipient unavailable.")
        for _ in range(2):
            require(
                api(employee, "POST", alerts + "confirm/", json={"token": manual["token"]})["accepted_count"] == 1,
                "Attendance confirmation was not replayable.",
            )
        Attendance.objects.create(tenant=tenant, session=session, enrollment=second, status="ABSENT")
        simulated_due = timezone.make_aware(datetime.combine(session.date, time(10, 0)))
        with patch.object(class_alerts, "timezone", wraps=timezone) as scheduler_clock:
            scheduler_clock.now.return_value = simulated_due
            require(
                class_alerts.run_due_class_alerts(lecture_id=session.lecture_id) == 0
                and class_alerts.run_due_class_alerts(lecture_id=session.lecture_id) == 0,
                "Scheduled attendance did not complete.",
            )
        require(
            ClassAttendanceAlertDelivery.objects.filter(session=session).count() == 2,
            "Unexpected duplicate attendance.",
        )
        boxes = list(ScheduledNotification.objects.filter(tenant=tenant, origin_type__in=ORIGINS).order_by("id"))
        require(
            len(boxes) == 4
            and {x.trigger for x in boxes} == {"weekly_class_guide", "check_in_complete", "absent_occurred"},
            "Expected two weekly reports and two attendance deliveries.",
        )
        # Only the automatically scheduled absence needs the isolated scheduler tick.
        auto_id = ClassAttendanceAlertDelivery.objects.get(session=session, automatic=True).outbox_id
        require(
            all(b.status == ScheduledNotification.Status.SENT for b in boxes if b.pk != auto_id),
            "A manual confirmation did not hand its own outboxes to the worker.",
        )
        logs = worker_receipts(tenant, [box for box in boxes if box.pk != auto_id])
        require(
            {r["target_id"] for r in logs if r["notification_type"] == "weekly_class_guide"}
            == {str(first.student_id), str(second.student_id)},
            "Sibling report receipt mismatch.",
        )
        # Change the sealed student's contact after automatic admission and before its scheduler tick.
        second.student.parent_phone = "01099000002"
        second.student.save(update_fields=["parent_phone"])
        process_due_notifications(notification_ids=[auto_id], batch_size=1)
        logs += worker_receipts(tenant, [box for box in boxes if box.pk == auto_id], rejected=True)
        retry = api(employee, "POST", alerts + "preview/", json={})
        require(
            retry["eligible_count"] == 1
            and len(retry["recipients"]) == 1
            and retry["recipients"][0]["enrollment_id"] == second.pk
            and mask_phone(second.student.parent_phone) in retry["recipients"][0]["reason"],
            "A new preview must identify only the corrected attendance recipient.",
        )
        for _ in range(2):
            require(
                api(employee, "POST", alerts + "confirm/", json={"token": retry["token"]})["accepted_count"] == 1,
                "Corrected attendance confirmation did not replay.",
            )
        replacement = (
            ClassAttendanceAlertDelivery.objects.select_related("outbox")
            .get(
                session=session,
                enrollment=second,
                current=True,
                automatic=False,
            )
            .outbox
        )
        require(
            replacement.recipient_fingerprint != next(b.recipient_fingerprint for b in boxes if b.pk == auto_id)
            and ScheduledNotification.objects.filter(tenant=tenant, origin_type__in=ORIGINS).count() == 5,
            "Corrected contact did not produce exactly one new destination.",
        )
        boxes.append(replacement)
        logs += worker_receipts(tenant, [replacement])
        require(
            api(employee, "POST", alerts + "preview/", json={})["eligible_count"] == 0,
            "Confirmed replacement was offered again.",
        )
        redis, locks, _ = cache_state({"owner_id": owner_id(), "messages": [r["sqs_message_id"] for r in logs]})
        poll(lambda: redis.exists(*locks), lambda count: count == 0, lambda _: False, "Guide worker lock release", 30)
        check_attendance_progress(tenant, password, admin, employee, first)
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        try:
            api(employee, "GET", base, 401)
        finally:
            membership.is_active = True
            membership.save(update_fields=["is_active"])
    return {
        "report_recipients": 2,
        "attendance_recipients": 2,
        "source_tenant_id": tenant.pk,
        "owner_tenant_id": owner_id(),
        "mock_calls": sum(r["success"] for r in logs),
        "contact_rejections": sum(r["failure_reason"] == "recipient_contact_changed" for r in logs),
        "log_ids": [r["id"] for r in logs],
        "outbox_ids": [x.pk for x in boxes],
    }
