from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.core.models import OpsAuditLog, Program, Tenant, TenantMembership
from apps.core.models.user import user_display_username, user_internal_username
from apps.core.r2_paths import video_raw_prefix
from apps.core.services.password import change_password
from apps.domains.parents.services import ensure_parent_account_for_student
from apps.core.services.student_grade_report_layout import (
    STUDENT_GRADE_REPORT_LAYOUT_KEY,
    ymath_student_grade_report_layout,
)
from apps.core.management.commands.setup_three_tenants import (
    DEFAULT_FEATURE_FLAGS,
    YMATH_FEATURE_FLAGS,
)


SCENARIO_CODE_PREFIX = "qa-ymath-realuse-"
SCENARIO_CODE_RE = re.compile(r"^qa-ymath-realuse-[a-z0-9-]+$")
DEFAULT_SCENARIO_CODE = "qa-ymath-realuse-20260805"
PASSWORD_ENV = "YMATH_REALUSE_SCENARIO_PASSWORD"
LOGIN_UAT_ACCOUNT_COUNT_PER_ROLE = 10
DEVELOPMENT_SETTINGS_MODULE = "apps.api.config.settings.development"
DEVELOPMENT_DATABASE_NAME = "academy_api_development"
DEVELOPMENT_DATABASE_USER = "academy_api_development_app"
DEVELOPMENT_R2_BUCKET = "academy-development-artifacts"
DEVELOPMENT_MOCK_ALIMTALK_PF_ID = "development-mock-pfid"
DEVELOPMENT_MESSAGING_OWNER_CODE = "academy-development-owner"
DEVELOPMENT_MESSAGING_OWNER_NAME = "Academy Development Owner"
DEVELOPMENT_MOCK_ACCOUNT_TEMPLATE_DEFINITIONS = {
    "password_find_otp": {
        "name": "[DEVELOPMENT QA] 대표 계정 인증",
        "subject": "계정 인증",
        "body": "인증번호 #{인증번호}",
    },
    "password_reset_student": {
        "name": "[DEVELOPMENT QA] 학생 비밀번호 재설정",
        "subject": "학생 비밀번호가 변경되었습니다",
        "body": (
            "#{학생이름}학생님, 비밀번호가 변경되었습니다.\n"
            "아이디: #{아이디}\n"
            "임시 비밀번호: #{임시비밀번호}\n"
            "#{비밀번호안내}\n"
            "#{사이트링크}"
        ),
    },
    "password_reset_parent": {
        "name": "[DEVELOPMENT QA] 학부모 비밀번호 재설정",
        "subject": "학부모 비밀번호가 변경되었습니다",
        "body": (
            "#{학생이름}학생 학부모님, 비밀번호가 변경되었습니다.\n"
            "아이디: #{아이디}\n"
            "임시 비밀번호: #{임시비밀번호}\n"
            "#{비밀번호안내}\n"
            "#{사이트링크}"
        ),
    },
}
LOGIN_UAT_RESERVED_USERNAME_PREFIXES = (
    "ymath-qa-student-",
    "ymath-qa-staff-",
    "staff-",
)
SCENARIO_ACTIVITY_AUDIT_ACTIONS = (
    "student_activity.login",
    "student_activity.screen_view",
    "student_activity.target_open",
    "student_support_view.start",
    "student_support_view.end",
    "student_support.action",
    "video.review_watch.allowance.update",
)
SCENARIO_PROVENANCE_ACTION = "development.qa.scenario"
SYNTHETIC_LONG_VIDEO_DURATION_SECONDS = 900
SYNTHETIC_LONG_VIDEO_HLS_PATH = "qa-fixtures/video-long/master.m3u8"
SYNTHETIC_LONG_VIDEO_TITLE = "장시간 재생 갱신 실사용 검증"
SYNTHETIC_LONG_VIDEO_ACCESS_MODE = "PROCTORED_CLASS"


def assert_isolated_runtime() -> None:
    database = settings.DATABASES.get("default", {})
    database_name = str(database.get("NAME") or "")
    database_user = str(database.get("USER") or "")
    database_engine = str(database.get("ENGINE") or "")
    settings_module = str(os.environ.get("DJANGO_SETTINGS_MODULE") or "")
    buckets = {
        str(getattr(settings, name, "") or "")
        for name in (
            "R2_AI_BUCKET",
            "R2_STORAGE_BUCKET",
            "R2_EXCEL_BUCKET",
            "R2_ADMIN_BUCKET",
            "R2_VIDEO_BUCKET",
        )
    }
    development_runtime = (
        settings_module == DEVELOPMENT_SETTINGS_MODULE
        and database_name == DEVELOPMENT_DATABASE_NAME
        and database_user == DEVELOPMENT_DATABASE_USER
        and buckets == {DEVELOPMENT_R2_BUCKET}
    )
    test_runtime = (
        (database_engine.endswith("sqlite3") or database_name == ":memory:" or "test" in database_name.lower())
        and buckets
        and all(name.startswith("test-") for name in buckets)
    )
    if development_runtime:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            current_database, current_user = cursor.fetchone()
        development_runtime = (
            current_database == DEVELOPMENT_DATABASE_NAME
            and current_user == DEVELOPMENT_DATABASE_USER
        )
    if not (development_runtime or test_runtime):
        raise CommandError(
            "Ymath real-use scenario is allowed only in the isolated development "
            "or test database with matching non-production R2 buckets."
        )


def _ymath_program_contract() -> tuple[dict, dict]:
    source = Program.objects.filter(tenant__code="ymath", is_active=True).order_by("id").first()
    feature_flags = dict(DEFAULT_FEATURE_FLAGS)
    feature_flags.update(YMATH_FEATURE_FLAGS)
    ui_config = {
        "login_title": "Ymath 실사용 검증",
        STUDENT_GRADE_REPORT_LAYOUT_KEY: ymath_student_grade_report_layout(),
    }
    if source:
        if isinstance(source.feature_flags, dict):
            feature_flags.update(source.feature_flags)
        if isinstance(source.ui_config, dict):
            ui_config.update(source.ui_config)
    feature_flags.update(YMATH_FEATURE_FLAGS)
    return feature_flags, ui_config


def _is_persistent_development_runtime() -> bool:
    database = settings.DATABASES.get("default", {})
    return (
        str(os.environ.get("DJANGO_SETTINGS_MODULE") or "") == DEVELOPMENT_SETTINGS_MODULE
        and str(database.get("NAME") or "") == DEVELOPMENT_DATABASE_NAME
        and str(database.get("USER") or "") == DEVELOPMENT_DATABASE_USER
    )


def ensure_development_messaging_baseline() -> None:
    """Converge exact owner templates needed by mock-only account real-use QA."""

    if not _is_persistent_development_runtime():
        raise CommandError("Development messaging fixtures require the persistent development runtime.")
    if str(os.environ.get("SOLAPI_MOCK") or "").strip().lower() not in {"1", "true", "yes"}:
        raise CommandError("Development messaging fixtures require SOLAPI_MOCK=true.")
    if str(getattr(settings, "SOLAPI_KAKAO_PF_ID", "") or "").strip() != DEVELOPMENT_MOCK_ALIMTALK_PF_ID:
        raise CommandError("Development messaging fixtures require the exact mock Alimtalk PFID.")

    from apps.domains.messaging.default_templates import get_default_templates
    from apps.domains.messaging.models import AutoSendConfig, MessageTemplate

    owner_id = int(getattr(settings, "OWNER_TENANT_ID", 1))
    if connection.vendor == "postgresql":
        if not connection.in_atomic_block:
            raise RuntimeError("Development messaging baseline requires transaction.atomic().")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ["development-messaging-owner"],
            )

    owner = Tenant.objects.select_for_update().filter(pk=owner_id).first()
    if owner is None:
        code_owner = (
            Tenant.objects.select_for_update()
            .filter(code=DEVELOPMENT_MESSAGING_OWNER_CODE)
            .first()
        )
        if code_owner is not None:
            raise CommandError("Development messaging owner code is assigned to an unexpected tenant ID.")
        existing_tenant = (
            Tenant.objects.select_for_update()
            .only("id")
            .order_by("id")
            .first()
        )
        if existing_tenant is not None:
            raise CommandError(
                "Development messaging owner is missing from a non-empty development database."
            )
        owner = Tenant(
            pk=owner_id,
            code=DEVELOPMENT_MESSAGING_OWNER_CODE,
            name=DEVELOPMENT_MESSAGING_OWNER_NAME,
            is_active=True,
        )
        owner.full_clean()
        owner.save(force_insert=True)
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                for statement in connection.ops.sequence_reset_sql(no_style(), [Tenant]):
                    cursor.execute(statement)
    elif (
        owner.code != DEVELOPMENT_MESSAGING_OWNER_CODE
        or owner.name != DEVELOPMENT_MESSAGING_OWNER_NAME
        or not owner.is_active
    ):
        raise CommandError("Development messaging owner tenant identity is not exact.")

    defaults = get_default_templates(owner.name)
    definitions = {
        trigger: {
            "name": defaults[trigger]["name"],
            "subject": defaults[trigger]["subject"],
            "body": defaults[trigger]["body"],
        }
        for trigger in ("registration_approved_student", "registration_approved_parent")
    }
    definitions.update(DEVELOPMENT_MOCK_ACCOUNT_TEMPLATE_DEFINITIONS)

    for trigger, definition in definitions.items():
        config = (
            AutoSendConfig.objects.select_for_update()
            .filter(tenant=owner, trigger=trigger)
            .first()
        )
        configured_template = config.template if config else None
        if (
            configured_template is not None
            and configured_template.tenant_id == owner.id
            and str(configured_template.solapi_template_id or "").strip()
            and configured_template.solapi_status == "APPROVED"
        ):
            config.enabled = True
            config.message_mode = "alimtalk"
            config.minutes_before = None
            config.delay_mode = "immediate"
            config.delay_value = None
            config.full_clean()
            config.save()
            continue

        mock_template_id = f"development-mock-{trigger}"
        fixtures = list(
            MessageTemplate.objects.select_for_update()
            .filter(tenant=owner, solapi_template_id=mock_template_id)
            .order_by("id")[:2]
        )
        if len(fixtures) > 1:
            raise CommandError(f"Ambiguous development mock template for {trigger}.")
        template = fixtures[0] if fixtures else MessageTemplate(tenant=owner)
        template.category = MessageTemplate.Category.SIGNUP
        template.name = definition["name"]
        template.subject = definition["subject"]
        template.body = definition["body"]
        template.solapi_template_id = mock_template_id
        template.solapi_status = "APPROVED"
        template.is_system = True
        template.is_user_default = False
        template.full_clean()
        template.save()

        if config is None:
            config = AutoSendConfig(tenant=owner, trigger=trigger)
        config.template = template
        config.enabled = True
        config.message_mode = "alimtalk"
        config.minutes_before = None
        config.delay_mode = "immediate"
        config.delay_value = None
        config.full_clean()
        config.save()


def ensure_development_notification_fixture(tenant: Tenant, trigger: str) -> None:
    """Provision the tenant-owned copy required by the isolated notification preview."""

    if not _is_persistent_development_runtime():
        raise CommandError("Development messaging fixtures require the persistent development runtime.")
    if str(os.environ.get("SOLAPI_MOCK") or "").strip().lower() not in {"1", "true", "yes"}:
        raise CommandError("Development messaging fixtures require SOLAPI_MOCK=true.")
    if not SCENARIO_CODE_RE.fullmatch(str(tenant.code or "")):
        raise CommandError("Development messaging fixture requires an exact qa-* tenant.")
    if not tenant.is_active or not tenant.messaging_is_active:
        raise CommandError("Development messaging fixture requires active tenant messaging.")

    from apps.domains.messaging.alimtalk_content_builders import (
        get_solapi_template_id,
        get_template_type,
    )
    from apps.domains.messaging.default_templates import get_default_templates
    from apps.domains.messaging.models import AutoSendConfig, MessageTemplate

    clinic_triggers = {"clinic_cancelled", "clinic_reservation_created"}
    if trigger not in clinic_triggers and trigger != "assignment_not_submitted":
        raise CommandError("Unsupported development messaging fixture.")
    if not get_template_type(trigger) or not get_solapi_template_id(trigger):
        raise CommandError("Development notification requires an approved common template mapping.")

    definition = get_default_templates(tenant.name or "학원")[trigger]
    config = (
        AutoSendConfig.objects.select_for_update()
        .filter(tenant=tenant, trigger=trigger)
        .first()
    )
    if config and (config.message_mode or "alimtalk").strip().lower() != "alimtalk":
        raise CommandError("Development notification fixture found a non-Alimtalk config.")
    template = config.template if config else None
    if template is not None and template.tenant_id != tenant.id:
        raise CommandError("Development notification fixture found a foreign template.")
    if template is None:
        templates = list(
            MessageTemplate.objects.select_for_update()
            .filter(tenant=tenant, name=definition["name"])
            .order_by("id")[:2]
        )
        if len(templates) > 1:
            raise CommandError("Ambiguous development notification template.")
        template = templates[0] if templates else MessageTemplate(tenant=tenant)
        template.category = definition["category"]
        template.name = definition["name"]
        template.subject = definition.get("subject", "")
        if trigger != "clinic_reservation_created":
            template.body = definition["body"]
        elif not templates:
            template.body = "#{예약상태} · #{날짜} #{시간}"
        template.is_system = True
        template.is_user_default = False
        template.full_clean()
        template.save()

    if config is None:
        config = AutoSendConfig(tenant=tenant, trigger=trigger)
    config.template = template
    config.enabled = trigger in clinic_triggers
    config.message_mode = "alimtalk"
    config.minutes_before = definition.get("minutes_before")
    config.delay_mode = "immediate"
    config.delay_value = None
    config.full_clean()
    config.save()


class Command(BaseCommand):
    help = (
        "Create an isolated Ymath-shaped teacher, roster, lectures, and sessions "
        "for real source-file product verification."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant-code", default=DEFAULT_SCENARIO_CODE)
        parser.add_argument("--teacher-username", default="ymath-qa-teacher")
        parser.add_argument("--student-count", type=int, default=6)
        parser.add_argument("--session-count", type=int, default=24)
        parser.add_argument(
            "--login-uat",
            action="store_true",
            help="Create a secret-free 10 student + 10 parent + 10 staff login manifest.",
        )
        parser.add_argument(
            "--synthetic-long-video",
            action="store_true",
            help=(
                "Create one metadata-only 15-minute HLS fixture and exactly two "
                "PROCTORED_CLASS student accesses in an isolated development/test runtime."
            ),
        )
        lifecycle = parser.add_mutually_exclusive_group()
        lifecycle.add_argument("--reset", action="store_true")
        lifecycle.add_argument("--destroy", action="store_true")

    def handle(self, *args, **options):
        tenant_code = str(options["tenant_code"] or "").strip().lower()
        if not SCENARIO_CODE_RE.fullmatch(tenant_code):
            raise CommandError("tenant-code must match ^qa-ymath-realuse-[a-z0-9-]+$.")
        teacher_username = str(options["teacher_username"] or "").strip()
        normalized_teacher_username = teacher_username.lower()
        if not teacher_username:
            raise CommandError("teacher-username must not be empty.")
        if (normalized_teacher_username in {"ymath-qa-resource-publisher", "ymath-qa-organization-owner"}
                or normalized_teacher_username.startswith(LOGIN_UAT_RESERVED_USERNAME_PREFIXES)):
            raise CommandError("teacher-username conflicts with a reserved login UAT username.")

        assert_isolated_runtime()
        if options["destroy"]:
            deleted = None
            residue = {"activity_audits": 0, "outstanding_tokens": 0}
            with transaction.atomic():
                self._lock_tenant_code(tenant_code)
                existing = self._exact_tenant_or_fail_on_case_variant(tenant_code)
                if existing is not None:
                    deleted = {
                        "tenant_id": existing.id,
                        "counts": self._tenant_counts(existing),
                        "users": existing.users.count(),
                    }
                    evidence = self._delete_scenario_tenant(existing)
                    deleted.update(evidence["deleted"])
                    deleted["users"] += evidence["deleted"]["retired_staff_users"]
                    residue = evidence["remaining"]

            remaining = self._remaining_for_code(tenant_code)
            video_residue = self._video_residue_for_code(tenant_code)
            if any(remaining.values()):
                raise CommandError(
                    "Isolated scenario cleanup found a same-code tenant or user residue: "
                    + json.dumps(remaining, ensure_ascii=False, sort_keys=True)
                )
            if any(video_residue.values()):
                raise CommandError(
                    "Isolated scenario cleanup found video residue: "
                    + json.dumps(video_residue, sort_keys=True)
                )

            if deleted is None:
                self.stdout.write(
                    json.dumps(
                        {
                            "status": "YMATH_REALUSE_SCENARIO_ABSENT",
                            "tenant_code": tenant_code,
                            "remaining": {"tenants": 0, "users": 0},
                            "residue": residue,
                            "video_residue": video_residue,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
                return

            self.stdout.write(
                json.dumps(
                    {
                        "status": "YMATH_REALUSE_SCENARIO_DESTROYED",
                        "tenant_code": tenant_code,
                        "tenant_id": deleted["tenant_id"],
                        "deleted": {
                            **deleted["counts"],
                            "users": deleted["users"],
                            "retired_staff_users": deleted["retired_staff_users"],
                            "activity_audits": deleted["activity_audits"],
                            "outstanding_tokens": deleted["outstanding_tokens"],
                            "clinic_mock_receipts": deleted["clinic_mock_receipts"],
                            **({"feedback_notifications": deleted["feedback_notifications"]}
                               if "feedback_notifications" in deleted else {}),
                            **({"weekly_mock_receipts": deleted["weekly_mock_receipts"]} if deleted.get("weekly_mock_receipts") else {}),
                        },
                        "remaining": remaining,
                        "residue": residue,
                        "video_residue": video_residue,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return

        login_uat = bool(options["login_uat"])
        student_count = LOGIN_UAT_ACCOUNT_COUNT_PER_ROLE if login_uat else int(options["student_count"])
        session_count = int(options["session_count"])
        synthetic_long_video = bool(options["synthetic_long_video"])
        if not 1 <= student_count <= 30:
            raise CommandError("student-count must be between 1 and 30.")
        if not 1 <= session_count <= 80:
            raise CommandError("session-count must be between 1 and 80.")
        if synthetic_long_video and student_count != 2:
            raise CommandError("--synthetic-long-video requires --student-count=2.")

        password = str(os.environ.get(PASSWORD_ENV) or "")
        if not password:
            raise CommandError(f"{PASSWORD_ENV} must be set.")
        if login_uat:
            parent_login_ids = {
                f"01099{index:06d}"
                for index in range(1, LOGIN_UAT_ACCOUNT_COUNT_PER_ROLE + 1)
            }
            if teacher_username in parent_login_ids:
                raise CommandError("teacher-username conflicts with a generated parent login identifier.")

        reset_counts = None
        synthetic_long_video_payload = None
        with transaction.atomic():
            self._lock_tenant_code(tenant_code)
            if _is_persistent_development_runtime():
                ensure_development_messaging_baseline()
            existing = self._exact_tenant_or_fail_on_case_variant(tenant_code)
            if login_uat and existing is not None and not options["reset"]:
                raise CommandError("--login-uat requires --reset when the tenant already exists.")
            if existing and options["reset"]:
                reset_counts = self._tenant_counts(existing)
                evidence = self._delete_scenario_tenant(existing)
                reset_counts["clinic_mock_receipts"] = evidence["deleted"]["clinic_mock_receipts"]
                if "feedback_notifications" in evidence["deleted"]:
                    reset_counts["feedback_notifications"] = evidence["deleted"]["feedback_notifications"]
                reset_counts["retired_staff_users"] = evidence["deleted"]["retired_staff_users"]

            tenant, _ = Tenant.objects.get_or_create(
                code=tenant_code,
                defaults={
                    "name": "Ymath 실사용 복제 검증",
                    "is_active": True,
                },
            )
            tenant.name = "Ymath 실사용 복제 검증"
            tenant.is_active = True
            tenant.save(update_fields=["name", "is_active"])
            if _is_persistent_development_runtime():
                ensure_development_notification_fixture(tenant, "clinic_cancelled")
                ensure_development_notification_fixture(tenant, "clinic_reservation_created")
                ensure_development_notification_fixture(tenant, "assignment_not_submitted")
            self._ensure_scenario_provenance(tenant)

            feature_flags, ui_config = _ymath_program_contract()
            if _is_persistent_development_runtime():
                feature_flags["weekly_class_guide"] = True
                if tenant_code.startswith("qa-ymath-realuse-fe-"):
                    feature_flags["teacher_drafts_qa"] = True
            program, _ = Program.objects.get_or_create(tenant=tenant)
            program.display_name = "Ymath 실사용 검증"
            program.brand_key = "ymath"
            program.login_variant = Program.LoginVariant.HAKWONPLUS
            program.plan = Program.Plan.ALL
            scenario_started_at = timezone.localdate()
            program.subscription_status = Program.SubscriptionStatus.ACTIVE
            program.subscription_started_at = scenario_started_at
            program.subscription_expires_at = scenario_started_at + timedelta(days=365)
            program.cancel_at_period_end = False
            program.feature_flags = feature_flags
            program.ui_config = ui_config
            program.is_active = True
            program.save()
            if existing is None and re.fullmatch(r"qa-ymath-realuse-fe-[0-9]+-[0-9]+-[a-f0-9]{12}", tenant_code):
                # The isolated frontend canary exercises active access with a prior unpaid bill.
                from apps.billing.models import Invoice

                Invoice.objects.create(
                    tenant=tenant, invoice_number=f"QA-FE-{tenant.pk}", plan=program.plan,
                    billing_mode="INVOICE_REQUEST", status="PENDING",
                    supply_amount=180000, tax_amount=18000, total_amount=198000,
                    period_start=scenario_started_at - timedelta(days=30),
                    period_end=scenario_started_at - timedelta(days=1),
                    due_date=scenario_started_at - timedelta(days=15),
                )

            teacher = self._ensure_user(
                tenant=tenant,
                login_username=teacher_username,
                password=password,
                name="Ymath QA 선생님",
                is_staff=True,
            )
            TenantMembership.ensure_active(
                tenant=tenant,
                user=teacher,
                role="admin",
            )

            if not login_uat:
                # Separate disposable owner; keep the existing admin fixture's role.
                organization_owner = self._ensure_user(
                    tenant=tenant,
                    login_username="ymath-qa-organization-owner",
                    password=password,
                    name="학원 설정 QA 대표",
                    is_staff=True,
                )
                TenantMembership.ensure_active(tenant=tenant, user=organization_owner, role="owner")
                # Disposable resource-sharing fixture; never configures a customer board.
                resource_publisher = self._ensure_user(
                    tenant=tenant,
                    login_username="ymath-qa-resource-publisher",
                    password=password,
                    name="자료게시판 QA 선생님",
                    is_staff=True,
                )
                TenantMembership.ensure_active(tenant=tenant, user=resource_publisher, role="teacher")
                ResourceAccess = apps.get_model("landing_public", "PublicResourceBoardAccess")
                ResourceAccess.objects.update_or_create(
                    tenant=tenant,
                    defaults={"publisher_one": teacher, "publisher_two": resource_publisher},
                )

            Lecture = apps.get_model("lectures", "Lecture")
            Session = apps.get_model("lectures", "Session")
            Enrollment = apps.get_model("enrollment", "Enrollment")
            SessionEnrollment = apps.get_model("enrollment", "SessionEnrollment")
            Student = apps.get_model("students", "Student")
            Staff = apps.get_model("staffs", "Staff")

            lecture_specs = (
                ("공통수학2 정규반", "공수", "#3158d4"),
                ("대수 심화반", "대수", "#7c3aed"),
            )
            lectures = []
            sessions = []
            start = date(2026, 8, 3)
            for lecture_index, (title, chip, color) in enumerate(lecture_specs):
                lecture, _ = Lecture.objects.update_or_create(
                    tenant=tenant,
                    title=title,
                    defaults={
                        "name": title,
                        "subject": "MATH",
                        "description": "실제 Ymath 원본 전수 검증용 격리 강의",
                        "lecture_time": "월·수 18:00" if lecture_index == 0 else "화·목 20:00",
                        "color": color,
                        "chip_label": chip,
                        "is_active": True,
                    },
                )
                lectures.append(lecture)
                for order in range(1, session_count + 1):
                    session, _ = Session.objects.update_or_create(
                        lecture=lecture,
                        section=None,
                        order=order,
                        defaults={
                            "session_type": Session.SessionType.REGULAR,
                            "regular_order": order,
                            "title": f"{order}차시 실사용 자료",
                            "date": start + timedelta(days=(order - 1) * 3 + lecture_index),
                        },
                    )
                    sessions.append(session)

            students = []
            parents = []
            for index in range(1, student_count + 1):
                student_user = self._ensure_user(
                    tenant=tenant,
                    login_username=f"ymath-qa-student-{index:02d}",
                    password=password,
                    name=f"검증학생 {index:02d}",
                    is_staff=False,
                )
                TenantMembership.ensure_active(
                    tenant=tenant,
                    user=student_user,
                    role="student",
                )
                parent = None
                if login_uat:
                    parent_result = ensure_parent_account_for_student(
                        tenant=tenant,
                        parent_phone=f"01099{index:06d}",
                        student_name=f"검증학생 {index:02d}",
                        initial_password=password,
                    )
                    parent = parent_result.parent
                    change_password(parent.user, password)
                    parents.append(parent)
                student_defaults = {
                    "name": f"검증학생 {index:02d}",
                    "ps_number": f"QA-{index:04d}",
                    "omr_code": f"98{index:06d}",
                    "phone": f"01098{index:06d}",
                    "parent_phone": f"01099{index:06d}",
                    "grade": 1 + ((index - 1) % 3),
                    "school_type": "HIGH",
                    "high_school": "검증고등학교",
                    "memo": "격리 개발환경 실사용 시나리오 학생",
                }
                if parent is not None:
                    student_defaults["parent"] = parent
                student, _ = Student.objects.update_or_create(
                    tenant=tenant,
                    user=student_user,
                    defaults=student_defaults,
                )
                students.append(student)
                for lecture in lectures:
                    enrollment, _ = Enrollment.objects.update_or_create(
                        tenant=tenant,
                        student=student,
                        lecture=lecture,
                        defaults={"status": "ACTIVE"},
                    )
                    lecture_sessions = [item for item in sessions if item.lecture_id == lecture.id]
                    for session in lecture_sessions:
                        SessionEnrollment.objects.get_or_create(
                            tenant=tenant,
                            enrollment=enrollment,
                            session=session,
                        )

            login_staff = []
            if login_uat:
                for index in range(1, LOGIN_UAT_ACCOUNT_COUNT_PER_ROLE + 1):
                    staff_user = self._ensure_user(
                        tenant=tenant,
                        login_username=f"ymath-qa-staff-{index:02d}",
                        password=password,
                        name=f"로그인 검증 직원 {index:02d}",
                        is_staff=True,
                    )
                    TenantMembership.ensure_active(
                        tenant=tenant,
                        user=staff_user,
                        role="staff",
                    )
                    staff, _ = Staff.objects.update_or_create(
                        tenant=tenant,
                        user=staff_user,
                        defaults={
                            "name": f"로그인 검증 직원 {index:02d}",
                            "phone": f"01097{index:06d}",
                            "is_active": True,
                        },
                    )
                    login_staff.append(staff)

            if synthetic_long_video:
                Video = apps.get_model("video", "Video")
                VideoAccess = apps.get_model("video", "VideoAccess")
                video, _ = Video.objects.update_or_create(
                    tenant=tenant,
                    session=sessions[0],
                    folder=None,
                    order=1,
                    defaults={
                        "title": SYNTHETIC_LONG_VIDEO_TITLE,
                        "source_type": Video.SourceType.UPLOADED,
                        "file_key": "",
                        "duration": SYNTHETIC_LONG_VIDEO_DURATION_SECONDS,
                        "status": Video.Status.READY,
                        "hls_path": SYNTHETIC_LONG_VIDEO_HLS_PATH,
                        "allow_skip": False,
                        "max_speed": 1.0,
                        "show_watermark": True,
                    },
                )
                fixture_enrollments = list(
                    Enrollment.objects.filter(
                        tenant=tenant,
                        lecture=lectures[0],
                        student__in=students,
                        status="ACTIVE",
                    ).order_by("student_id")
                )
                if len(fixture_enrollments) != 2:
                    raise CommandError(
                        "Synthetic long-video fixture requires exactly two active enrollments."
                    )
                for enrollment in fixture_enrollments:
                    VideoAccess.objects.update_or_create(
                        video=video,
                        enrollment=enrollment,
                        defaults={
                            "access_mode": SYNTHETIC_LONG_VIDEO_ACCESS_MODE,
                            "rule": "once",
                            "is_override": True,
                        },
                    )
                synthetic_long_video_payload = {
                    "access_mode": SYNTHETIC_LONG_VIDEO_ACCESS_MODE,
                    "duration_seconds": SYNTHETIC_LONG_VIDEO_DURATION_SECONDS,
                    "hls_path": SYNTHETIC_LONG_VIDEO_HLS_PATH,
                    "video_accesses": len(fixture_enrollments),
                    "video_id": video.id,
                }

            if login_uat:
                self._validate_login_uat_contract(
                    tenant=tenant,
                    teacher=teacher,
                    students=students,
                    parents=parents,
                    staffs=login_staff,
                )
                self._validate_active_login_identifiers(
                    tenant=tenant,
                    teacher=teacher,
                    students=students,
                    parents=parents,
                    staffs=login_staff,
                )

        if reset_counts is not None:
            self.stdout.write(
                self.style.WARNING(
                    "Deleted isolated scenario tenant before rebuild: "
                    + json.dumps(reset_counts, ensure_ascii=False, sort_keys=True)
                )
            )

        payload = {
            "status": "YMATH_REALUSE_SCENARIO_READY",
            "tenant_code": tenant.code,
            "tenant_id": tenant.id,
            "teacher_username": teacher_username,
            "teacher_user_id": teacher.id,
            "subscription_expires_at": program.subscription_expires_at.isoformat(),
            "student_ids": [student.id for student in students],
            "lecture_ids": [lecture.id for lecture in lectures],
            "session_ids": [session.id for session in sessions],
            "counts": self._tenant_counts(tenant),
            "video_state": self._video_residue_for_code(tenant.code),
        }
        if synthetic_long_video_payload is not None:
            payload["synthetic_long_video"] = synthetic_long_video_payload
        if login_uat:
            accounts = [
                {
                    "role": "student",
                    "username": user_display_username(student.user),
                    "landing_path": "/student",
                }
                for student in students
            ]
            accounts.extend(
                {
                    "role": "parent",
                    "username": user_display_username(parent.user),
                    "landing_path": "/student",
                }
                for parent in parents
            )
            accounts.extend(
                {
                    "role": "staff",
                    "username": user_display_username(staff.user),
                    "landing_path": "/workspace/mobile",
                }
                for staff in login_staff
            )
            payload["login_manifest"] = {
                "schema_version": 1,
                "tenant_code": tenant.code,
                "account_count": len(accounts),
                "accounts": accounts,
            }
        self.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))

    @staticmethod
    def _lock_tenant_code(tenant_code: str) -> None:
        if connection.vendor != "postgresql":
            return
        if not connection.in_atomic_block:
            raise RuntimeError("tenant-code advisory lock requires transaction.atomic().")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"ymath-realuse:{tenant_code}"],
            )

    @staticmethod
    def _exact_tenant_or_fail_on_case_variant(tenant_code: str):
        matches = list(
            Tenant.objects.select_for_update()
            .filter(code__iexact=tenant_code)
            .only("id", "code")
            .order_by("id")
        )
        variants = [tenant.code for tenant in matches if tenant.code != tenant_code]
        if variants:
            raise CommandError(
                "A case-variant tenant code already exists; refusing setup or destroy."
            )
        return next((tenant for tenant in matches if tenant.code == tenant_code), None)

    @staticmethod
    def _ensure_user(*, tenant, login_username, password, name, is_staff):
        User = get_user_model()
        internal_username = user_internal_username(tenant, login_username)
        user, _ = User.objects.get_or_create(
            username=internal_username,
            defaults={
                "tenant": tenant,
                "name": name,
                "is_active": True,
                "is_staff": is_staff,
            },
        )
        user.tenant = tenant
        user.name = name
        user.is_active = True
        user.is_staff = is_staff
        user.save(update_fields=["tenant", "name", "is_active", "is_staff"])
        change_password(user, password)
        return user

    @staticmethod
    def _remaining_for_code(tenant_code: str) -> dict[str, int]:
        return {
            "tenants": Tenant.objects.filter(code__iexact=tenant_code).count(),
            "users": get_user_model().objects.filter(tenant__code__iexact=tenant_code).count(),
        }

    @staticmethod
    def _video_residue_for_code(tenant_code: str) -> dict[str, int]:
        Video = apps.get_model("video", "Video")
        return Command._video_state_for_scope(
            Video.all_with_deleted.filter(tenant__code__iexact=tenant_code),
            {"video__tenant__code__iexact": tenant_code},
        )

    @staticmethod
    def _synthetic_long_video_state(tenant_code: str, tenant_id: int, video_id: int) -> dict[str, int]:
        if any(type(value) is not int or not 0 < value <= 9223372036854775807 for value in (tenant_id, video_id)):
            raise CommandError("Synthetic long-video target must use positive integer IDs.")
        tenant = Command._exact_tenant_or_fail_on_case_variant(tenant_code)
        if tenant is None or tenant.pk != tenant_id:
            raise CommandError("Synthetic long-video tenant identity mismatch.")
        Video = apps.get_model("video", "Video")
        videos = Video.objects.filter(
            pk=video_id, tenant_id=tenant_id, session__lecture__tenant_id=tenant_id,
            source_type=Video.SourceType.UPLOADED, status=Video.Status.READY, file_key="",
            hls_path=SYNTHETIC_LONG_VIDEO_HLS_PATH, duration=SYNTHETIC_LONG_VIDEO_DURATION_SECONDS,
        )
        if not videos.exists():
            raise CommandError("Synthetic long-video fixture identity mismatch.")
        return Command._video_state_for_scope(videos, {"video_id": video_id, "video__tenant_id": tenant_id})

    @staticmethod
    def _video_state_for_scope(videos, video_scope: dict) -> dict[str, int]:
        VideoAccess = apps.get_model("video", "VideoAccess")
        VideoProgress = apps.get_model("video", "VideoProgress")
        VideoPlaybackSession = apps.get_model("video", "VideoPlaybackSession")
        VideoPlaybackEvent = apps.get_model("video", "VideoPlaybackEvent")
        events = VideoPlaybackEvent.objects.filter(**video_scope)
        sessions = VideoPlaybackSession.objects.filter(**video_scope)
        return {
            "active_playback_sessions": sessions.filter(status="ACTIVE").count(),
            "playback_events": events.count(),
            "playback_sessions": sessions.count(),
            "player_errors": events.filter(event_type="PLAYER_ERROR").count(),
            "proctored_video_accesses": VideoAccess.objects.filter(
                **video_scope,
                access_mode="PROCTORED_CLASS",
            ).count(),
            "video_accesses": VideoAccess.objects.filter(**video_scope).count(),
            "video_progresses": VideoProgress.objects.filter(**video_scope).count(),
            "videos": videos.count(),
            "violated_events": events.filter(violated=True).count(),
        }

    @staticmethod
    def _delete_scenario_tenant(tenant) -> dict[str, dict[str, int]]:
        """Remove owned payroll facts before their protected WorkType parent."""
        if not connection.in_atomic_block:
            raise RuntimeError("Scenario deletion requires transaction.atomic().")
        # Hold parent rows against new FK links until tenant deletion commits.
        for name in ("Staff", "WorkType"):
            model = apps.get_model("staffs", name)
            list(model.objects.filter(tenant=tenant).order_by("pk").select_for_update().values_list("pk", flat=True))
        record_ids = []
        payroll_relations = (
            ("WorkRecord", ("staff", "work_type")),
            ("StaffWorkType", ("staff", "work_type")),
            ("ExpenseRecord", ("staff",)),
            ("WorkMonthLock", ("staff",)),
            ("PayrollSnapshot", ("staff",)),
        )
        for name, relations in payroll_relations:
            model = apps.get_model("staffs", name)
            owned_ids = list(
                model.objects.filter(tenant=tenant).order_by("pk")
                .select_for_update().values_list("pk", flat=True)
            )
            if name == "WorkRecord":
                record_ids = owned_ids
            related_scope = Q(tenant=tenant)
            exact_scope = {"tenant": tenant}
            for relation in relations:
                related_scope |= Q(**{f"{relation}__tenant": tenant})
                exact_scope[f"{relation}__tenant"] = tenant
            if model.objects.filter(related_scope).exclude(**exact_scope).exists():
                raise CommandError("Cross-tenant payroll references prevent scenario deletion.")
        # Validate the whole bounded payroll graph before even token/audit deletion.
        retired_ids = Command._retired_scenario_staff_ids(tenant)
        evidence = Command._cleanup_ephemeral_evidence(tenant, retired_ids)
        notification_ids = Command._delete_clinic_mock_receipts(tenant, {str(pk) for pk in retired_ids})
        from apps.core.services.development_qa_weekly_receipts import deleted_mock_receipts
        started = Command._scenario_ownership_start(tenant)
        Command._delete_reviewed_notice_receipts(tenant, started)
        guide_ids = deleted_mock_receipts(tenant, started)
        feedback_ids, feedback_count = Command._delete_feedback_notifications(tenant, started)
        audit_ids = set(OpsAuditLog.objects.filter(target_tenant=tenant)
                        .filter(Q(actor_user_id__in=retired_ids) | Q(target_user_id__in=retired_ids))
                        .values_list("pk", flat=True))
        # PROTECT is checked while Django collects the tenant cascade, before
        # any collected WorkRecord is deleted. Keep the product FK unchanged.
        WorkRecord = apps.get_model("staffs", "WorkRecord")
        deleted, _ = WorkRecord.objects.filter(tenant=tenant, pk__in=record_ids).delete()
        if deleted != len(record_ids):
            raise CommandError("Scenario payroll deletion count mismatch.")
        tenant.delete()
        if feedback_ids:
            outbox = apps.get_model("core", "PlatformPushOutbox")
            if outbox.objects.filter(kind="feedback", item_id__in=feedback_ids).exists():
                raise CommandError("Isolated feedback notification cleanup incomplete.")
            evidence["deleted"]["feedback_notifications"] = feedback_count
        Command._delete_retired_scenario_staff(retired_ids, audit_ids)
        if notification_ids:
            # The source FK uses SET_NULL. Check the original PKs independently of that FK.
            NotificationLog = apps.get_model("messaging", "NotificationLog")
            if NotificationLog.objects.filter(pk__in=notification_ids).exists():
                raise CommandError("Isolated clinic cleanup left a verified mock receipt.")
        evidence["deleted"]["clinic_mock_receipts"] = len(notification_ids)
        if guide_ids and apps.get_model("messaging", "NotificationLog").objects.filter(pk__in=guide_ids).exists():
            raise CommandError("Isolated weekly guide receipt cleanup incomplete.")
        if guide_ids:
            evidence["deleted"]["weekly_mock_receipts"] = len(guide_ids)
        evidence["deleted"]["retired_staff_users"] = len(retired_ids)
        return evidence

    @staticmethod
    def _delete_reviewed_notice_receipts(tenant, started):
        """The teacher receipt protects its actor, even inside a disposable tenant cascade."""
        model = apps.get_model("teacher_app", "TeacherOpsExecution")
        receipts = model.objects.select_for_update().filter(tenant=tenant, result__kind="notice")
        owned = list(receipts.order_by("pk"))
        if not owned:
            return
        if not started or not SCENARIO_CODE_RE.fullmatch(tenant.code):
            raise CommandError("Teacher notice cleanup requires an exact QA ownership seal.")
        ids = [row.pk for row in owned]
        audits = OpsAuditLog.objects.select_for_update().filter(
            target_tenant=tenant, action="teacher.assistant.notice", result="success", created_at__gte=started,
            actor_user__tenant=tenant, payload__execution_id__in=[str(pk) for pk in ids],
        )
        matches = list(audits.order_by("pk"))
        evidence = {(a.payload["execution_id"], a.actor_user_id, a.payload.get("post_id")) for a in matches}
        if len(matches) != len(ids) or any(
            r.created_at < started or r.status != "succeeded" or not r.result.get("post_id")
            or (str(r.pk), r.actor_user_id, r.result["post_id"]) not in evidence for r in owned
        ):
            raise CommandError("Teacher notice evidence differs from the sealed QA scenario.")
        audit_ids = [row.pk for row in matches]
        if (receipts.filter(pk__in=ids).delete()[0] != len(ids)
                or audits.filter(pk__in=audit_ids).delete()[0] != len(audit_ids)
                or model.objects.filter(pk__in=ids).exists() or OpsAuditLog.objects.filter(pk__in=audit_ids).exists()):
            raise CommandError("Teacher notice receipt cleanup was incomplete.")

    @staticmethod
    def _delete_feedback_notifications(tenant, started):
        # Outbox item_id is polymorphic and has no FK to the disposable support post.
        posts = apps.get_model("community", "PostEntity").objects.select_for_update().filter(
            tenant=tenant, post_type="board", support_kind="feedback", author_role="staff",
        ).order_by("pk")
        owned = dict(posts.values_list("pk", "created_at"))
        if not owned:
            return [], 0
        if started is None or any(created < started for created in owned.values()):
            raise CommandError("Feedback predates the exact QA ownership seal.")
        outbox = apps.get_model("core", "PlatformPushOutbox")
        rows = outbox.objects.select_for_update().filter(kind="feedback", item_id__in=owned)
        ids = []
        for row in rows.order_by("pk"):
            if row.created_at < owned[row.item_id] or row.status == "processing":
                raise CommandError("Feedback notification ownership or delivery is unresolved.")
            ids.append(row.pk)
        deleted, _ = rows.filter(pk__in=ids).delete()
        if deleted != len(ids):
            raise CommandError("Feedback notification cleanup count mismatch.")
        return list(owned), deleted

    @staticmethod
    def _retired_scenario_staff_ids(tenant) -> list[int]:
        # Staff retirement clears the preferred tenant and preserves the inactive membership.
        User = get_user_model()
        candidates = list(User.objects.select_for_update().filter(
            tenant__isnull=True, is_active=False, is_superuser=False,
            username__startswith=f"t{tenant.pk}_", tenant_memberships__tenant=tenant,
            tenant_memberships__role__in=("staff", "teacher"), tenant_memberships__is_active=False,
        ).order_by("pk").values_list("pk", "date_joined"))
        if not candidates:
            return []
        started = Command._scenario_ownership_start(tenant)
        if started is None or any(joined < started for _, joined in candidates):
            raise CommandError("Retired staff account predates the exact QA ownership seal.")
        ids = [pk for pk, _ in candidates]
        memberships = list(TenantMembership.objects.select_for_update().filter(user_id__in=ids)
                           .order_by("user_id", "pk").values_list("user_id", "tenant_id", "is_active", "role"))
        if ([m[0] for m in memberships] != ids
                or any(t != tenant.pk or active or role not in ("staff", "teacher") for _, t, active, role in memberships)):
            raise CommandError("Retired scenario staff ownership is ambiguous.")
        return ids

    @staticmethod
    def _delete_retired_scenario_staff(ids, audit_ids):
        if not ids:
            return
        from django.db.models.deletion import Collector

        User = get_user_model()
        users = User.objects.filter(pk__in=ids, tenant__isnull=True, is_active=False, is_superuser=False)
        collector = Collector(using=users.db)
        collector.collect(list(users))
        if (set(collector.data) != {User} or {u.pk for u in collector.data[User]} != set(ids)
                or any(q.exists() for q in collector.fast_deletes)):
            raise CommandError("Retired scenario staff still has dependent rows after tenant cleanup.")
        for (field, value), batches in collector.field_updates.items():
            for batch in batches:
                affected = {obj.pk for obj in batch}
                if affected and (field.model is not OpsAuditLog or field.name not in ("actor_user", "target_user")
                                 or value is not None or not affected.issubset(audit_ids)):
                    raise CommandError("Retired scenario staff still has references outside its verified audit rows.")
        count, _ = collector.delete()
        if count != len(ids) or User.objects.filter(pk__in=ids).exists():
            raise CommandError("Retired scenario staff deletion count mismatch.")

    @staticmethod
    def _delete_clinic_mock_receipts(tenant, retired_staff_ids=()) -> list[int]:
        """Reconcile common-owner receipts with the sealed source's automatic clinic outbox."""
        from apps.core.services.development_qa_clinic_receipts import TRIGGERS, verified_route

        NotificationLog = apps.get_model("messaging", "NotificationLog")
        ScheduledNotification = apps.get_model("messaging", "ScheduledNotification")
        origins = [f"clinic.{trigger}" for trigger in TRIGGERS]
        outboxes = ScheduledNotification.objects.select_for_update().filter(
            tenant=tenant, origin_type__in=origins,
        ).exclude(status=ScheduledNotification.Status.CANCELLED).order_by("pk")
        # Direct, source-owned deliveries cascade normally. Common-owner sends need separate receipts.
        boxes = []
        for box in outboxes:
            if not isinstance(box.payload, dict):
                raise CommandError("Cannot identify the source of a development clinic outbox.")
            if box.payload.get("tenant_id") == tenant.pk and box.payload.get("source_tenant_id") is None:
                continue
            boxes.append(box)
        receipts = NotificationLog.objects.filter(
            source_tenant=tenant, origin_type__in=origins,
        ).exclude(tenant=tenant)
        rows = list(receipts.select_for_update().order_by("pk"))
        if not boxes and not rows:
            return []
        owner_id = int(getattr(settings, "OWNER_TENANT_ID", 1))
        started = Command._scenario_ownership_start(tenant)
        owner_matches = Tenant.objects.filter(
            pk=owner_id, code=DEVELOPMENT_MESSAGING_OWNER_CODE, name=DEVELOPMENT_MESSAGING_OWNER_NAME, is_active=True,
        ).exists()
        if not started or not owner_matches or any(row.tenant_id != owner_id for row in rows):
            raise CommandError("Cannot prove the development clinic receipt owner or scenario seal.")

        by_key = {box.business_idempotency_key: box for box in boxes}
        if (len(by_key) != len(boxes) or len(rows) != len(boxes)
                or by_key.keys() != {row.business_idempotency_key for row in rows}):
            raise CommandError("Development clinic outbox and receipt inventories differ. Retry after delivery.")
        for row in rows:
            box = by_key[row.business_idempotency_key]
            event = (box.payload.get("event_type"), box.payload.get("origin_type"), box.payload.get("origin_id"))
            if event != (box.trigger, box.origin_type, box.origin_id):
                raise CommandError("Cannot verify the clinic outbox event against its original delivery payload.")
            if (box.created_at < started or box.status != "sent" or not box.origin_id or box.origin_type != f"clinic.{box.trigger}"
                    or not row.success or row.status != "sent" or row.sent_at < started
                    or not re.fullmatch(r"mock-[0-9a-f]{12}", row.provider_message_id)
                    or not re.fullmatch(r"[0-9a-f]{64}", row.business_idempotency_key)
                    or not re.fullmatch(r"[0-9a-f]{64}", row.recipient_fingerprint)
                    or row.target_type not in {"student", "parent", "clinic_teacher"}
                    or not re.fullmatch(r"[1-9][0-9]*", row.target_id)
                    or row.message_mode != "alimtalk"):
                raise CommandError("Cannot verify a completed automatic clinic mock receipt.")
            expected = {
                "notification_type": box.trigger, "origin_type": box.origin_type, "origin_id": box.origin_id,
                "recipient_fingerprint": box.recipient_fingerprint, "message_mode": box.payload.get("message_mode"),
                "tenant_id": box.payload.get("tenant_id"), "source_tenant_id": box.payload.get("source_tenant_id"),
                "target_type": box.payload.get("target_type"), "target_id": str(box.payload.get("target_id")),
            }
            if any(getattr(row, field) != value for field, value in expected.items()):
                raise CommandError("Cannot verify an automatic clinic mock receipt against its source outbox.")
            if not verified_route(box, row, retired_staff_ids=retired_staff_ids):
                raise CommandError("Cannot verify the original development clinic recipient.")

        ids = [row.pk for row in rows]
        deleted, _ = receipts.filter(tenant_id=owner_id, pk__in=ids).delete()
        if deleted != len(ids):
            raise CommandError("Development clinic receipt deletion count mismatch.")
        return ids

    @staticmethod
    def _cleanup_ephemeral_evidence(tenant, retired_staff_ids=()) -> dict[str, dict[str, int]]:
        """Delete only transient evidence owned by one exact disposable scenario."""

        user_ids = list(tenant.users.values_list("id", flat=True))
        user_ids.extend(retired_staff_ids)
        token_rows = OutstandingToken.objects.filter(user_id__in=user_ids)
        token_ids = list(token_rows.values_list("id", flat=True))
        activity_rows = Command._owned_activity_rows(tenant=tenant, user_ids=user_ids)
        activity_ids = list(activity_rows.values_list("id", flat=True))

        deleted = {
            "activity_audits": len(activity_ids),
            "outstanding_tokens": len(token_ids),
        }
        if activity_ids:
            OpsAuditLog.objects.filter(id__in=activity_ids).delete()
        if token_ids:
            OutstandingToken.objects.filter(id__in=token_ids).delete()
        remaining = {
            "activity_audits": OpsAuditLog.objects.filter(id__in=activity_ids).count(),
            "outstanding_tokens": OutstandingToken.objects.filter(id__in=token_ids).count(),
        }
        if any(remaining.values()):
            raise CommandError(
                "Isolated scenario cleanup left owned token or activity-audit residue: "
                + json.dumps(remaining, sort_keys=True)
            )
        return {"deleted": deleted, "remaining": remaining}

    @staticmethod
    def _owned_database_residue(tenant) -> dict[str, int]:
        user_ids = list(tenant.users.values_list("id", flat=True))
        activity_rows = Command._owned_activity_rows(tenant=tenant, user_ids=user_ids)
        return {
            "activity_audits": activity_rows.count(),
            "outstanding_tokens": OutstandingToken.objects.filter(user_id__in=user_ids).count(),
        }

    @staticmethod
    def _owned_activity_rows(*, tenant, user_ids):
        activity_rows = OpsAuditLog.objects.filter(
            Q(action__in=SCENARIO_ACTIVITY_AUDIT_ACTIONS, target_user_id__in=user_ids, actor_user_id__in=user_ids)
            | Q(action="student.initial_accounts", target_user_id__in=user_ids, actor_user__isnull=True)
            | Q(action="student.initial_password_repair", actor_user_id__in=user_ids, target_user__isnull=True),
            target_tenant=tenant,
            created_at__lte=timezone.now(),
        )
        ownership_started_at = Command._scenario_ownership_start(tenant)
        if ownership_started_at is None:
            if activity_rows.exists():
                raise CommandError(
                    "Refusing to delete scenario activity without an exact QA ownership provenance seal."
                )
            return activity_rows.none()
        return activity_rows.filter(created_at__gte=ownership_started_at)

    @staticmethod
    def _scenario_ownership_start(tenant):
        ownership_started_at = (
            OpsAuditLog.objects.filter(
                action="development.qa.setup",
                target_tenant=tenant,
                result="success",
                payload__tenant_code=tenant.code,
                payload__tenant_id=tenant.id,
            )
            .order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if ownership_started_at is None:
            ownership_started_at = (
                OpsAuditLog.objects.filter(
                    action=SCENARIO_PROVENANCE_ACTION,
                    target_tenant=tenant,
                    result="success",
                    payload__tenant_code=tenant.code,
                    payload__tenant_id=tenant.id,
                )
                .order_by("created_at")
                .values_list("created_at", flat=True)
                .first()
            )
        return ownership_started_at

    @staticmethod
    def _ensure_scenario_provenance(tenant) -> None:
        exact = {
            "action": SCENARIO_PROVENANCE_ACTION,
            "target_tenant": tenant,
            "result": "success",
            "payload__tenant_code": tenant.code,
            "payload__tenant_id": tenant.id,
        }
        if not OpsAuditLog.objects.filter(**exact).exists():
            OpsAuditLog.objects.create(
                action=SCENARIO_PROVENANCE_ACTION,
                actor_username="setup_ymath_realuse_scenario",
                target_tenant=tenant,
                payload={"tenant_code": tenant.code, "tenant_id": tenant.id},
                result="success",
            )

    @staticmethod
    def _qa_r2_prefixes(tenant_id: int) -> tuple[str, ...]:
        if isinstance(tenant_id, bool) or not isinstance(tenant_id, int) or tenant_id <= 0:
            raise CommandError("Frontend QA R2 cleanup requires an exact positive tenant ID.")
        return (
            f"tenants/{tenant_id}/",
            f"excel/{tenant_id}/",
            f"tenant-logos/{tenant_id}/",
            f"landing/{tenant_id}/assets/",
            f"landing-public/reviews/{tenant_id}/",
            f"landing-public/resources/{tenant_id}/",
            f"matchup-showcase-snapshots/tenant_{tenant_id}/",
            f"exports/{tenant_id}/",
        )

    @staticmethod
    def _r2_storage_client():
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            endpoint_url=settings.R2_ENDPOINT,
            region_name=settings.R2_REGION,
            aws_access_key_id=settings.R2_ACCESS_KEY,
            aws_secret_access_key=settings.R2_SECRET_KEY,
            config=Config(
                connect_timeout=10,
                read_timeout=10,
                retries={"total_max_attempts": 2},
            ),
        )

    @staticmethod
    def _qa_video_raw_state(*, tenant_id: int, session_id: int, key: str | None = None) -> dict[str, int]:
        """Inventory the sealed session on the same credential that performs cleanup."""
        assert_isolated_runtime()
        if any(type(scope_id) is not int or scope_id <= 0 for scope_id in (tenant_id, session_id)):
            raise CommandError("QA video inspection requires exact tenant and session IDs.")
        prefix = f"{video_raw_prefix(tenant_id)}{session_id}/"
        client = Command._r2_storage_client()
        bucket = settings.R2_VIDEO_BUCKET
        counts = {}
        for name, operation, entries in (
            ("objects", "list_objects_v2", "Contents"),
            ("uploads", "list_multipart_uploads", "Uploads"),
        ):
            counts[name] = 0
            for page in client.get_paginator(operation).paginate(Bucket=bucket, Prefix=prefix):
                for entry in page.get(entries) or ():
                    if key is None or entry.get("Key") != key:
                        raise CommandError("Unexpected storage in the sealed QA video session.")
                    counts[name] += 1
        return counts

    @staticmethod
    def _qa_video_multipart_lecture_id(*, tenant_id: int, session_id: int) -> int:
        Session = apps.get_model("lectures", "Session")
        lecture_id = Session.objects.filter(
            pk=session_id, lecture__tenant_id=tenant_id, lecture__is_system=False,
        ).values_list("lecture_id", flat=True).first()
        if lecture_id is None:
            raise CommandError("The sealed QA video session is missing or out of scope.")
        return lecture_id

    @staticmethod
    def _qa_video_multipart_row(*, tenant_id: int, session_id: int):
        """Resolve zero or one synthetic server-created row, including a retired row."""
        Command._qa_video_multipart_lecture_id(tenant_id=tenant_id, session_id=session_id)
        Video = apps.get_model("video", "Video")
        rows = list(Video.all_with_deleted.select_for_update().filter(session_id=session_id).order_by("pk")[:2])
        if len(rows) > 1:
            raise CommandError("Unexpected video rows in the sealed QA session.")
        if not rows:
            return None
        row = rows[0]
        if row.tenant_id != tenant_id or row.source_type != Video.SourceType.UPLOADED or row.reused_from_id:
            raise CommandError("The video row is outside the sealed upload scope.")
        Command._assert_qa_video_raw_key(tenant_id=tenant_id, session_id=session_id, key=row.file_key)
        return row

    @staticmethod
    def _qa_video_multipart_readback(video, *, objects: int) -> dict:
        assert_isolated_runtime()
        Video = apps.get_model("video", "Video")
        if video.status not in Video.Status.values or objects not in (0, 1):
            raise CommandError("Unexpected QA video status or completed object count.")
        Job = apps.get_model("video", "VideoTranscodeJob")
        batch_submitted = Job.objects.filter(video=video).exclude(aws_batch_job_id="").exists()
        content_length = None
        if objects == 1:
            Command._assert_qa_video_raw_key(tenant_id=video.tenant_id, session_id=video.session_id, key=video.file_key)
            result = Command._r2_storage_client().head_object(Bucket=settings.R2_VIDEO_BUCKET, Key=video.file_key)
            content_length = result.get("ContentLength")
            if type(content_length) is not int or content_length <= 0:
                raise CommandError("Unexpected QA video content length.")
        return {"status": video.status, "content_length": content_length, "batch_submitted": batch_submitted}

    @staticmethod
    def _assert_qa_video_raw_key(*, tenant_id: int, session_id: int, key: str) -> None:
        if any(type(scope_id) is not int or scope_id <= 0 for scope_id in (tenant_id, session_id)):
            raise CommandError("QA video cleanup requires exact tenant and session IDs.")
        prefix = f"{video_raw_prefix(tenant_id)}{session_id}/"
        if not isinstance(key, str) or not key.startswith(prefix) or not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.mp4",
            key[len(prefix):],
        ):
            raise CommandError("QA video cleanup requires an exact scoped raw MP4 key.")

    @staticmethod
    def _cleanup_qa_video_raw_upload(*, tenant_id: int, session_id: int, key: str) -> dict[str, int]:
        """Clean one synthetic MP4 key after fixed QA has verified scenario ownership."""
        assert_isolated_runtime()
        Command._assert_qa_video_raw_key(tenant_id=tenant_id, session_id=session_id, key=key)

        client = Command._r2_storage_client()
        bucket = settings.R2_VIDEO_BUCKET

        def exact_entries(operation, entries):
            for page in client.get_paginator(operation).paginate(Bucket=bucket, Prefix=key):
                for entry in page.get(entries) or ():
                    if entry.get("Key") != key:
                        raise CommandError("R2 returned an entry outside the exact QA video key.")
                    yield entry

        uploads = list(exact_entries("list_multipart_uploads", "Uploads"))
        objects = list(exact_entries("list_objects_v2", "Contents"))
        upload_ids = [entry.get("UploadId") for entry in uploads]
        if any(not isinstance(upload_id, str) or not upload_id for upload_id in upload_ids):
            raise CommandError("R2 returned an invalid QA video upload identity.")
        for upload_id in upload_ids:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        if objects:
            client.delete_object(Bucket=bucket, Key=key)
        remaining_uploads = list(exact_entries("list_multipart_uploads", "Uploads"))
        remaining_objects = list(exact_entries("list_objects_v2", "Contents"))
        if remaining_uploads or remaining_objects:
            raise CommandError("QA video cleanup could not verify zero storage residue.")
        return {"aborted": len(upload_ids), "deleted": len(objects), "remaining": 0}

    @staticmethod
    def _cleanup_qa_r2_objects(*, tenant_id: int, retry_delete_500: bool = True) -> dict[str, int]:
        """Count acknowledged deletions and verify that each disposable-tenant prefix is empty."""

        assert_isolated_runtime()
        from botocore.exceptions import ClientError

        client = Command._r2_storage_client()
        deleted = 0
        for prefix in Command._qa_r2_prefixes(tenant_id):
            acknowledged = set()
            while True:
                page = client.list_objects_v2(
                    Bucket=settings.R2_STORAGE_BUCKET,
                    Prefix=prefix,
                    MaxKeys=1000,
                )
                keys = [item["Key"] for item in page.get("Contents") or []]
                if any(not key.startswith(prefix) for key in keys):
                    raise CommandError("R2 returned an object outside the exact QA prefix.")
                if not keys:
                    break
                if acknowledged.intersection(keys):
                    raise CommandError("R2 still lists a QA object after acknowledging its deletion.")
                try:
                    response = client.delete_objects(
                        Bucket=settings.R2_STORAGE_BUCKET,
                        Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
                    )
                except ClientError as error:
                    if (not retry_delete_500 or error.operation_name != "DeleteObjects"
                            or error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 500):
                        raise
                    # The service may already have deleted some keys despite returning 500.
                    retry_delete_500 = False
                    time.sleep(2)
                    continue
                errors = response.get("Errors") or []
                if errors:
                    raise CommandError(
                        f"Frontend QA R2 cleanup failed for {len(errors)} object(s)."
                    )
                acknowledged.update(keys)
            deleted += len(acknowledged)
        return {"deleted": deleted, "remaining": 0}

    @staticmethod
    def _non_database_residue(*, tenant_id: int | None, tenant_code: str) -> dict[str, int]:
        client = Command._r2_storage_client()
        r2_objects = 0
        if tenant_id is not None:
            for prefix in Command._qa_r2_prefixes(tenant_id):
                continuation_token = None
                while True:
                    request = {
                        "Bucket": settings.R2_STORAGE_BUCKET,
                        "Prefix": prefix,
                        "MaxKeys": 1000,
                    }
                    if continuation_token:
                        request["ContinuationToken"] = continuation_token
                    page = client.list_objects_v2(**request)
                    r2_objects += len(page.get("Contents") or [])
                    if not page.get("IsTruncated"):
                        break
                    continuation_token = page["NextContinuationToken"]

        marker = f"QA_TENANT={tenant_code}".encode()
        processes = 0
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                environment = (entry / "environ").read_bytes().split(b"\0")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            if marker in environment:
                processes += 1

        expected_port = f"{18000:04X}"
        listeners = 0
        for filename in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in Path(filename).read_text().splitlines()[1:]:
                columns = line.split()
                if len(columns) >= 4 and columns[1].rsplit(":", 1)[-1] == expected_port and columns[3] == "0A":
                    listeners += 1
        return {"listeners": listeners, "processes": processes, "r2_objects": r2_objects}

    @staticmethod
    def _validate_login_uat_contract(*, tenant, teacher, students, parents, staffs) -> None:
        Student = apps.get_model("students", "Student")
        Parent = apps.get_model("parents", "Parent")
        Staff = apps.get_model("staffs", "Staff")
        memberships = TenantMembership.objects.filter(tenant=tenant, is_active=True)
        role_counts = {role: memberships.filter(role=role).count() for role in ("student", "parent", "staff", "admin")}
        model_counts = {
            "student": Student.objects.filter(tenant=tenant).count(),
            "parent": Parent.objects.filter(tenant=tenant).count(),
            "staff": Staff.objects.filter(tenant=tenant).count(),
        }
        account_user_ids = [student.user_id for student in students]
        account_user_ids.extend(parent.user_id for parent in parents)
        account_user_ids.extend(staff.user_id for staff in staffs)
        expected = LOGIN_UAT_ACCOUNT_COUNT_PER_ROLE
        valid = (
            model_counts == {"student": expected, "parent": expected, "staff": expected}
            and role_counts == {"student": expected, "parent": expected, "staff": expected, "admin": 1}
            and len(account_user_ids) == expected * 3
            and len(set(account_user_ids)) == expected * 3
            and memberships.filter(role="admin", user=teacher).count() == 1
        )
        if not valid:
            raise CommandError(
                "Login UAT database contract mismatch: "
                + json.dumps(
                    {
                        "model_counts": model_counts,
                        "role_counts": role_counts,
                        "distinct_manifest_users": len(set(account_user_ids)),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )

    @staticmethod
    def _validate_active_login_identifiers(*, tenant, teacher, students, parents, staffs) -> None:
        identifiers: dict[str, set[int]] = defaultdict(set)
        memberships = (
            TenantMembership.objects
            .filter(tenant=tenant, is_active=True, user__is_active=True)
            .select_related("user")
        )
        for membership in memberships:
            identifier = user_display_username(membership.user).strip()
            if identifier:
                identifiers[identifier].add(membership.user_id)

        Parent = apps.get_model("parents", "Parent")
        for parent in (
            Parent.objects
            .filter(
                tenant=tenant,
                user__is_active=True,
                user__tenant_memberships__tenant=tenant,
                user__tenant_memberships__role="parent",
                user__tenant_memberships__is_active=True,
            )
            .select_related("user")
            .distinct()
        ):
            identifier = str(parent.phone or "").strip()
            if identifier:
                identifiers[identifier].add(parent.user_id)

        expected_identifiers = {user_display_username(teacher): teacher.id}
        expected_identifiers.update(
            {user_display_username(student.user): student.user_id for student in students}
        )
        expected_identifiers.update({str(parent.phone): parent.user_id for parent in parents})
        expected_identifiers.update(
            {user_display_username(staff.user): staff.user_id for staff in staffs}
        )
        ambiguous = {
            identifier: sorted(user_ids)
            for identifier, user_ids in identifiers.items()
            if len(user_ids) != 1
        }
        unresolved = {
            identifier: {
                "expected_user_id": expected_user_id,
                "resolved_user_ids": sorted(identifiers.get(identifier, set())),
            }
            for identifier, expected_user_id in expected_identifiers.items()
            if identifiers.get(identifier) != {expected_user_id}
        }
        if ambiguous or unresolved:
            raise CommandError(
                "Login UAT display identifier contract mismatch: "
                + json.dumps(
                    {"ambiguous": ambiguous, "unresolved": unresolved},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )

    @staticmethod
    def _tenant_counts(tenant) -> dict[str, int]:
        model_names = {
            "students": ("students", "Student"),
            "parents": ("parents", "Parent"),
            "staffs": ("staffs", "Staff"),
            "work_records": ("staffs", "WorkRecord"),
            "lectures": ("lectures", "Lecture"),
            "sessions": ("lectures", "Session"),
            "enrollments": ("enrollment", "Enrollment"),
            "exams": ("exams", "Exam"),
            "homeworks": ("homework_results", "Homework"),
        }
        counts = {}
        for label, (app_label, model_name) in model_names.items():
            model = apps.get_model(app_label, model_name)
            if label == "sessions":
                counts[label] = model.objects.filter(lecture__tenant=tenant).count()
            else:
                counts[label] = model.objects.filter(tenant=tenant).count()
        return counts
