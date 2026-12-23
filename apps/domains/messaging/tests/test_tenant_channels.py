from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.core.models import Tenant
from apps.domains.messaging.models import (
    AlimtalkChannelBinding,
    AlimtalkTemplateBinding,
    AutoSendConfig,
    MessageTemplate,
    NotificationLog,
)
from apps.domains.messaging.tenant_channels import (
    TenantAlimtalkRouteError,
    build_template_fingerprint,
    get_tenant_channel_status,
    required_common_template_ids,
    resolve_alimtalk_delivery_route,
)
from apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel import (
    _current_category_code,
    _provider_variable_names,
)
from academy.adapters.messaging.solapi_template_client import clone_kakao_template


def _template(template_id: str, *, status: str = "APPROVED", content: str = "안내"):
    return {
        "templateId": template_id,
        "name": "알림톡 안내",
        "status": status,
        "content": content,
        "categoryCode": "001001",
        "messageType": "BA",
        "emphasizeType": "NONE",
        "buttons": [],
        "quickReplies": [],
        "highlight": {},
        "item": {},
        "securityFlag": False,
    }


class SolapiTemplateCloneTests(SimpleTestCase):
    @patch("academy.adapters.messaging.solapi_template_client.requests.post")
    def test_clone_preserves_item_list_and_omits_empty_provider_defaults(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"templateId": "TENANT-TEMPLATE"}
        source = _template("SOURCE", content="#{선생님메모}")
        source.update({
            "emphasizeType": "ITEM_LIST",
            "header": "수업 안내",
            "highlight": {"title": "#{학원명}", "description": "#{학생이름}"},
            "item": {
                "list": [{"title": "일정", "description": "#{날짜}"}],
                "summary": {"title": None, "description": None},
            },
            "imageId": None,
        })

        clone_kakao_template(
            api_key="key",
            api_secret="secret",
            channel_id="TENANT-CHANNEL",
            source_template=source,
            name="tenant copy",
            category_code="003001",
        )

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["channelId"], "TENANT-CHANNEL")
        self.assertEqual(payload["emphasizeType"], "ITEM_LIST")
        self.assertEqual(payload["categoryCode"], "003001")
        self.assertEqual(payload["header"], "수업 안내")
        self.assertEqual(
            payload["item"],
            {"list": [{"title": "일정", "description": "#{날짜}"}]},
        )
        self.assertNotIn("imageId", payload["highlight"])
        self.assertNotIn("imageId", payload)

    def test_fingerprint_ignores_review_category_and_empty_response_defaults(self):
        source = _template("SOURCE", content="#{안내}")
        destination = {
            **source,
            "categoryCode": "004001",
            "highlight": {"title": None, "description": None, "imageId": None},
            "item": {"list": None, "summary": None},
        }

        self.assertEqual(
            build_template_fingerprint(source),
            build_template_fingerprint(destination),
        )

    def test_current_categories_are_selected_from_template_semantics(self):
        registration = _template("REGISTRATION")
        registration["variables"] = [
            {"name": "#{학생아이디}"},
            {"name": "#{학생비밀번호}"},
        ]
        otp = _template("OTP")
        otp["variables"] = [{"name": "#{인증번호}"}]
        clinic = _template("CLINIC")
        clinic["item"] = {
            "list": [
                {"title": "장소", "description": "#{장소}"},
                {"title": "날짜", "description": "#{날짜}"},
                {"title": "시간", "description": "#{시간}"},
            ]
        }
        clinic_change = _template("CLINIC-CHANGE")
        clinic_change["item"] = {
            "list": [
                {"title": "기존일정", "description": "#{기존일정}"},
                {"title": "변동사항", "description": "#{변동사항}"},
            ]
        }
        feedback = _template("FEEDBACK")
        feedback["item"] = {
            "list": [
                {"title": "강의", "description": "#{강의}"},
                {"title": "차시", "description": "#{차시}"},
            ]
        }
        withdrawal = _template("WITHDRAWAL")
        withdrawal["variables"] = [
            {"name": "#{학원명}"},
            {"name": "#{학생이름2}"},
        ]

        self.assertEqual(_provider_variable_names(otp), {"인증번호"})
        self.assertEqual(_current_category_code(registration), "001001")
        self.assertEqual(_current_category_code(otp), "001002")
        self.assertEqual(_current_category_code(clinic), "003001")
        self.assertEqual(_current_category_code(clinic_change), "003002")
        self.assertEqual(_current_category_code(feedback), "005001")
        self.assertEqual(_current_category_code(withdrawal), "004002")

    def test_dedicated_report_clone_requires_provider_category_and_variables(self):
        report = _template("REPORT", content="#{학원명} #{시험명} 성적표 제출 안내\n#{사이트링크}")
        report["variables"] = [{"name": key} for key in ("#{학원명}", "#{시험명}", "#{사이트링크}")]
        report["categoryCode"] = "004001"
        self.assertEqual(_current_category_code(report), "004001")
        with self.assertRaises(CommandError):
            _current_category_code({**report, "categoryCode": "TE"})
        with self.assertRaises(CommandError):
            _current_category_code({**report, "variables": report["variables"][:-1]})

    def test_report_button_matches_both_destinations_and_title(self):
        from apps.domains.messaging import school_report_card as card

        source = {
            **card.PROVIDER_FIELDS, "categoryCode": "004001",
            "variables": [{"name": "#{" + name + "}"} for name in card.VARIABLES],
        }
        self.assertEqual(_current_category_code(source), "004001")
        self.assertTrue(card.matches_provider(source))
        for field in ("linkMo", "linkPc", "buttonName"):
            changed = {**source, "buttons": [{**source["buttons"][0], field: "changed"}]}
            with self.subTest(field=field), self.assertRaises(CommandError):
                _current_category_code(changed)
        with self.assertRaises(CommandError):
            _current_category_code({**source, "emphasizeTitle": "다른 시험"})
        with self.assertRaises(CommandError):
            _current_category_code({**source, "variables": source["variables"][:-1]})

    def test_report_button_substitution_matches_solapi_wire_variables(self):
        from apps.domains.messaging import school_report_card as card
        from apps.worker.messaging_worker.sqs_main import _build_variables_dict

        for school, host, student, term in [
            ("가나다학원", "a.example.test", "가학생", "2026학년도 1학기 중간고사"),
            ("다른 학원", "b.example.test", "나학생", "2027학년도 2학기 기말고사"),
        ]:
            url = f"https://{host}/student/submit/school-report?academic_year={term[:4]}"
            values, body, preview = card.render(school, student, term, url)
            wire = _build_variables_dict([{"key": k, "value": v} for k, v in values.items()])
            self.assertEqual(wire["#{시험명}"], term)
            self.assertEqual(wire["#{학생이름}"], student)
            self.assertEqual(wire["#{학원명}"], school)
            for platform in ("linkMo", "linkPc"):
                target = card.PROVIDER_FIELDS["buttons"][0][platform]
                self.assertEqual(target.replace("#{성적표제출주소}", wire["#{성적표제출주소}"]), url)
            self.assertIn(url, preview)
            self.assertNotIn(url, body)


class TenantChannelRoutingTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            code="tenant-channel",
            name="Tenant Channel",
            kakao_pfid="UNTRUSTED-LEGACY-PFID",
            messaging_provider="ppurio",
        )

    def _binding(self, status=AlimtalkChannelBinding.Status.ACTIVE):
        now = timezone.now()
        return AlimtalkChannelBinding.objects.create(
            tenant=self.tenant,
            channel_id="VERIFIED-CHANNEL",
            status=status,
            verified_at=now,
            last_synced_at=now,
        )

    def test_legacy_tenant_fields_never_change_delivery_route(self):
        route = resolve_alimtalk_delivery_route(
            source_tenant_id=self.tenant.id,
            common_channel_id="COMMON-CHANNEL",
            common_template_id="COMMON-TEMPLATE",
        )

        self.assertEqual(route.source, "common_owner")
        self.assertEqual(route.channel_id, "COMMON-CHANNEL")

    def test_pending_verified_channel_keeps_common_route(self):
        self._binding(AlimtalkChannelBinding.Status.PENDING_TEMPLATES)

        route = resolve_alimtalk_delivery_route(
            source_tenant_id=self.tenant.id,
            common_channel_id="COMMON-CHANNEL",
            common_template_id="COMMON-TEMPLATE",
        )

        self.assertEqual(route.source, "common_owner")

    def test_active_channel_requires_approved_exact_fingerprint_mapping(self):
        channel = self._binding()
        AlimtalkTemplateBinding.objects.create(
            channel=channel,
            source_template_id="COMMON-TEMPLATE",
            channel_template_id="TENANT-TEMPLATE",
            status="APPROVED",
            source_fingerprint="same",
            channel_fingerprint="same",
            last_synced_at=timezone.now(),
        )

        route = resolve_alimtalk_delivery_route(
            source_tenant_id=self.tenant.id,
            common_channel_id="COMMON-CHANNEL",
            common_template_id="COMMON-TEMPLATE",
        )

        self.assertEqual(route.source, "tenant_verified")
        self.assertEqual(route.channel_id, "VERIFIED-CHANNEL")
        self.assertEqual(route.template_id, "TENANT-TEMPLATE")

    def test_active_channel_fails_closed_when_mapping_is_missing(self):
        self._binding()

        with self.assertRaisesMessage(
            TenantAlimtalkRouteError,
            "tenant_channel_template_unavailable",
        ):
            resolve_alimtalk_delivery_route(
                source_tenant_id=self.tenant.id,
                common_channel_id="COMMON-CHANNEL",
                common_template_id="COMMON-TEMPLATE",
            )

    @patch(
        "apps.domains.messaging.tenant_channels.required_common_template_ids",
        return_value=("COMMON-TEMPLATE",),
    )
    def test_status_projection_distinguishes_pending_templates(self, _required):
        channel = self._binding(AlimtalkChannelBinding.Status.PENDING_TEMPLATES)
        channel.test_template_id = "TEST-TEMPLATE"
        channel.test_template_fingerprint = "f" * 64
        channel.save(update_fields=["test_template_id", "test_template_fingerprint"])

        status = get_tenant_channel_status(self.tenant.id)

        self.assertTrue(status["custom_channel_registered"])
        self.assertEqual(status["custom_channel_status"], "pending_templates")
        self.assertEqual(status["channel_source"], "tenant_pending")
        self.assertTrue(status["custom_channel_test_available"])
        self.assertNotIn("VERIFIED-CHANNEL", status["custom_channel_reference"])

    @patch(
        "apps.domains.messaging.tenant_channels.required_common_template_ids",
        return_value=("COMMON-TEMPLATE",),
    )
    def test_status_projection_suspends_an_active_channel_with_drift(self, _required):
        self._binding(AlimtalkChannelBinding.Status.ACTIVE)

        status = get_tenant_channel_status(self.tenant.id)

        self.assertEqual(status["custom_channel_status"], "suspended")
        self.assertEqual(status["channel_source"], "tenant_suspended")
        self.assertTrue(status["custom_channel_routing_blocked"])


@override_settings(
    SOLAPI_API_KEY="shared-key",
    SOLAPI_API_SECRET="shared-secret",
    SOLAPI_KAKAO_PF_ID="COMMON-CHANNEL",
    SOLAPI_SENDER="0212345678",
    OWNER_TENANT_ID=1,
    MESSAGING_TENANT_BINDING_KEY="test-binding-key",
)
class TenantChannelCommandTests(TestCase):
    def setUp(self):
        self.owner = Tenant.objects.create(id=1, code="owner", name="Owner")
        self.tenant = Tenant.objects.create(id=3, code="limglish", name="임근혁 영어")

    def _active_channel_with_optional_template(self):
        now = timezone.now()
        channel = AlimtalkChannelBinding.objects.create(
            tenant=self.tenant, channel_id="VERIFIED-CHANNEL", status="active",
            verified_at=now, last_synced_at=now,
        )
        for trigger, sid in [("password_find_otp", "OTP"), ("qna_answered", "QNA")]:
            template = MessageTemplate.objects.create(
                tenant=self.owner, name=trigger, body=trigger,
                solapi_template_id=sid, solapi_status="APPROVED",
            )
            AutoSendConfig.objects.create(
                tenant=self.owner, trigger=trigger, template=template, enabled=True,
            )
        for sid in set(required_common_template_ids()) - {"QNA"}:
            AlimtalkTemplateBinding.objects.create(
                channel=channel, source_template_id=sid, channel_template_id=f"verified-{sid}",
                status="APPROVED", source_fingerprint="same", channel_fingerprint="same",
                last_synced_at=now,
            )
        return channel

    @patch("apps.domains.messaging.solapi_sender_client.get_active_sender_numbers", return_value=["0212345678"])
    @patch("apps.domains.messaging.views.info_views.can_manage_messaging_settings", return_value=True)
    def test_unused_opt_in_does_not_block_info_or_diagnostics(self, _manage, _numbers):
        from apps.domains.messaging.alimtalk_content_builders import SOLAPI_ATTENDANCE
        from apps.domains.messaging.views.info_views import (
            ChannelCheckView, MessagingInfoView, TestCredentialsView,
        )

        channel = self._active_channel_with_optional_template()
        request = SimpleNamespace(tenant=self.tenant)
        info = MessagingInfoView().get(request).data
        self.assertTrue(info["alimtalk_available"])
        self.assertEqual(info["custom_channel_status"], "active")
        self.assertEqual(info["custom_channel_required_templates"], channel.template_bindings.count())
        self.assertEqual(info["custom_channel_approved_templates"], channel.template_bindings.count())
        self.assertTrue(ChannelCheckView().get(request).data["shared"])
        self.assertTrue(TestCredentialsView().post(request).data["all_ok"])
        self.assertIn("QNA", required_common_template_ids())
        for sid in (SOLAPI_ATTENDANCE, "OTP"):
            route = resolve_alimtalk_delivery_route(
                source_tenant_id=self.tenant.id, common_channel_id="COMMON", common_template_id=sid,
            )
            self.assertEqual(route.source, "tenant_verified")
        with self.assertRaises(TenantAlimtalkRouteError):
            resolve_alimtalk_delivery_route(
                source_tenant_id=self.tenant.id, common_channel_id="COMMON", common_template_id="QNA",
            )

    def test_manual_school_report_does_not_suspend_an_existing_channel(self):
        from apps.support.messaging.school_report_requests import school_report_alimtalk_template

        channel = self._active_channel_with_optional_template()
        before = get_tenant_channel_status(self.tenant.id)
        trigger = "school_report_request"
        template = MessageTemplate.objects.create(
            tenant=self.owner, name=trigger, body="#{학원명} #{시험명} 성적표 제출 안내\n#{사이트링크}",
            solapi_template_id="REPORT", solapi_status="APPROVED",
        )
        AutoSendConfig.objects.create(tenant=self.owner, trigger=trigger, template=template, enabled=False)
        self.assertEqual(get_tenant_channel_status(self.tenant.id), before)
        self.assertIn("REPORT", required_common_template_ids())

        self.tenant.domains.update_or_create(is_primary=True, defaults={"host": "school.example.test"})
        AutoSendConfig.objects.create(tenant=self.tenant, trigger=trigger, message_mode="alimtalk", enabled=False)
        self.assertIsNone(school_report_alimtalk_template(self.tenant))
        mapping = AlimtalkTemplateBinding.objects.create(
            channel=channel, source_template_id="REPORT", channel_template_id="tenant-report",
            status="APPROVED", source_fingerprint="same", channel_fingerprint="same",
            last_synced_at=timezone.now(),
        )
        self.assertEqual(school_report_alimtalk_template(self.tenant), template)
        for status in ("PENDING", "REJECTED"):
            template.solapi_status = status
            template.save(update_fields=["solapi_status"])
            self.assertIsNone(school_report_alimtalk_template(self.tenant))
            self.assertEqual(get_tenant_channel_status(self.tenant.id), before)
        template.solapi_status = "APPROVED"
        template.save(update_fields=["solapi_status"])
        self.assertEqual(school_report_alimtalk_template(self.tenant), template)
        mapping.channel_fingerprint = "drift"
        mapping.save()
        self.assertIsNone(school_report_alimtalk_template(self.tenant))
        self.assertEqual(get_tenant_channel_status(self.tenant.id), before)

    def test_opt_in_is_tenant_scoped_and_rechecked_after_toggle_and_mapping(self):
        channel = self._active_channel_with_optional_template()
        opt_in = AutoSendConfig.objects.create(tenant=self.tenant, trigger="qna_answered", enabled=False)
        self.assertEqual(get_tenant_channel_status(self.tenant.id)["custom_channel_status"], "active")
        opt_in.enabled = True
        opt_in.save()
        self.assertTrue(get_tenant_channel_status(self.tenant.id)["custom_channel_routing_blocked"])
        mapping = AlimtalkTemplateBinding.objects.create(
            channel=channel, source_template_id="QNA", channel_template_id="tenant-qna",
            status="APPROVED", source_fingerprint="same", channel_fingerprint="drift",
            last_synced_at=timezone.now(),
        )
        self.assertTrue(get_tenant_channel_status(self.tenant.id)["custom_channel_routing_blocked"])
        mapping.channel_fingerprint = "same"
        mapping.save()
        self.assertEqual(get_tenant_channel_status(self.tenant.id)["custom_channel_status"], "active")

    def test_unselected_optional_template_cannot_mask_a_broken_required_mapping(self):
        channel = self._active_channel_with_optional_template()
        otp = channel.template_bindings.get(source_template_id="OTP")
        for field, value in (("channel_template_id", "  "), ("source_fingerprint", ""), ("status", "PENDING")):
            with self.subTest(field=field):
                channel.template_bindings.filter(pk=otp.pk).update(**{field: value})
                self.assertTrue(get_tenant_channel_status(self.tenant.id)["custom_channel_routing_blocked"])
                otp.save()

    def test_worker_context_translates_only_at_the_provider_boundary(self):
        from apps.worker.messaging_worker.sqs_main import (
            _resolve_tenant_delivery_context,
        )

        now = timezone.now()
        channel = AlimtalkChannelBinding.objects.create(
            tenant=self.tenant,
            channel_id="NEW-CHANNEL",
            status="active",
            verified_at=now,
            last_synced_at=now,
        )
        AlimtalkTemplateBinding.objects.create(
            channel=channel,
            source_template_id="SOURCE-TEMPLATE",
            channel_template_id="TENANT-TEMPLATE",
            status="APPROVED",
            source_fingerprint="same",
            channel_fingerprint="same",
            last_synced_at=now,
        )

        context = _resolve_tenant_delivery_context(
            self.owner.id,
            self.tenant.id,
            "SOURCE-TEMPLATE",
        )

        self.assertEqual(context["billing_tenant_id"], self.tenant.id)
        self.assertEqual(context["channel"]["pf_id"], "NEW-CHANNEL")
        self.assertEqual(context["template_id"], "TENANT-TEMPLATE")
        self.assertEqual(context["channel_source"], "tenant_verified")

    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.required_common_template_ids",
        return_value=("SOURCE-TEMPLATE",),
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.list_kakao_templates"
    )
    def test_dry_run_does_not_trust_or_persist_legacy_fields(self, list_templates, _required):
        self.tenant.kakao_pfid = "LEGACY"
        self.tenant.messaging_provider = "ppurio"
        self.tenant.save(update_fields=["kakao_pfid", "messaging_provider"])
        source = _template("SOURCE-TEMPLATE")
        list_templates.side_effect = [[source], []]

        call_command(
            "configure_tenant_alimtalk_channel",
            tenant_code="limglish",
            channel_id="NEW-CHANNEL",
        )

        self.assertFalse(AlimtalkChannelBinding.objects.exists())
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.kakao_pfid, "LEGACY")
        self.assertEqual(self.tenant.messaging_provider, "ppurio")

    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.required_common_template_ids",
        return_value=("SOURCE-TEMPLATE",),
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.list_kakao_templates"
    )
    def test_configuration_rejects_an_unapproved_common_source(
        self,
        list_templates,
        _required,
    ):
        list_templates.side_effect = [
            [_template("SOURCE-TEMPLATE", status="REJECTED")],
            [],
        ]

        with self.assertRaisesMessage(
            CommandError,
            "common_provider_templates_unapproved=1",
        ):
            call_command(
                "configure_tenant_alimtalk_channel",
                tenant_code="limglish",
                channel_id="NEW-CHANNEL",
            )

    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.required_common_template_ids",
        return_value=("SOURCE-TEMPLATE",),
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.request_kakao_template_inspection"
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.clone_kakao_template"
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.list_kakao_templates"
    )
    def test_apply_clones_requests_review_and_persists_pending_binding(
        self,
        list_templates,
        clone_template,
        request_inspection,
        _required,
    ):
        source = _template("SOURCE-TEMPLATE", content="정본 안내")
        source["variables"] = [
            {"name": "#{학생아이디}"},
            {"name": "#{학생비밀번호}"},
        ]
        pending = _template("TENANT-TEMPLATE", status="INSPECTING", content="정본 안내")
        test_template = _template("TEST-TEMPLATE", content="인증번호 #{인증번호}")
        test_template.update({"name": "인증번호", "variables": [{"name": "인증번호"}]})
        list_templates.side_effect = [[source], [test_template], [pending, test_template]]
        clone_template.return_value = _template(
            "TENANT-TEMPLATE", status="PENDING", content="정본 안내"
        )
        request_inspection.return_value = pending

        call_command(
            "configure_tenant_alimtalk_channel",
            tenant_code="limglish",
            channel_id="NEW-CHANNEL",
            apply=True,
            activate_if_ready=True,
        )

        channel = AlimtalkChannelBinding.objects.get(tenant=self.tenant)
        self.assertEqual(channel.status, "pending_templates")
        self.assertEqual(channel.test_template_id, "TEST-TEMPLATE")
        mapping = channel.template_bindings.get(source_template_id="SOURCE-TEMPLATE")
        self.assertEqual(mapping.channel_template_id, "TENANT-TEMPLATE")
        self.assertEqual(mapping.status, "INSPECTING")
        clone_template.assert_called_once()
        request_inspection.assert_called_once()

    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.required_common_template_ids",
        return_value=("SOURCE-TEMPLATE",),
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.request_kakao_template_inspection"
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.clone_kakao_template"
    )
    @patch(
        "apps.domains.messaging.management.commands.configure_tenant_alimtalk_channel.list_kakao_templates"
    )
    def test_apply_resumes_inspection_for_an_existing_pending_copy(
        self,
        list_templates,
        clone_template,
        request_inspection,
        _required,
    ):
        source = _template("SOURCE-TEMPLATE", content="정본 안내")
        pending = _template("TENANT-TEMPLATE", status="PENDING", content="정본 안내")
        inspecting = {**pending, "status": "INSPECTING"}
        list_templates.side_effect = [[source], [pending], [inspecting]]
        request_inspection.return_value = inspecting

        call_command(
            "configure_tenant_alimtalk_channel",
            tenant_code="limglish",
            channel_id="NEW-CHANNEL",
            apply=True,
        )

        clone_template.assert_not_called()
        request_inspection.assert_called_once_with(
            api_key="shared-key",
            api_secret="shared-secret",
            template_id="TENANT-TEMPLATE",
            comment="학원 운영 알림톡 전용 템플릿입니다.",
        )
        mapping = AlimtalkTemplateBinding.objects.get(
            source_template_id="SOURCE-TEMPLATE"
        )
        self.assertEqual(mapping.status, "INSPECTING")

    @patch(
        "apps.domains.messaging.management.commands.send_tenant_alimtalk_channel_test.list_kakao_templates"
    )
    @patch("apps.worker.messaging_worker.config.load_config")
    @patch("apps.worker.messaging_worker.sqs_main.send_one_alimtalk")
    def test_live_test_is_alimtalk_only_and_idempotent(
        self,
        send_one,
        load_config,
        list_templates,
    ):
        live = _template("TEST-TEMPLATE", content="인증번호 #{인증번호}")
        live.update({"name": "인증번호", "variables": [{"name": "인증번호"}]})
        now = timezone.now()
        AlimtalkChannelBinding.objects.create(
            tenant=self.tenant,
            channel_id="NEW-CHANNEL",
            status="pending_templates",
            verified_at=now,
            last_synced_at=now,
            test_template_id="TEST-TEMPLATE",
            test_template_fingerprint=build_template_fingerprint(live),
        )
        list_templates.return_value = [live]
        load_config.return_value = SimpleNamespace(SOLAPI_SENDER="0212345678")
        send_one.return_value = {"status": "ok", "group_id": "provider-group"}

        kwargs = {
            "tenant_code": "limglish",
            "to": "0101234567",
            "idempotency_key": "test-once",
            "confirm_live": True,
        }
        call_command("send_tenant_alimtalk_channel_test", **kwargs)
        call_command("send_tenant_alimtalk_channel_test", **kwargs)

        send_one.assert_called_once()
        self.assertEqual(send_one.call_args.kwargs["pf_id"], "NEW-CHANNEL")
        self.assertEqual(send_one.call_args.kwargs["template_id"], "TEST-TEMPLATE")
        log = NotificationLog.objects.get(origin_type="tenant_channel_test")
        self.assertEqual(log.status, "sent")
        self.assertTrue(log.success)
        self.assertEqual(log.message_mode, "alimtalk")
        self.assertTrue(log.provider_message_id)
        self.assertNotIn("0101234567", log.recipient_summary)
