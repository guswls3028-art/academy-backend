import os
import secrets
import subprocess
import sys
from importlib import import_module
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.middleware.csrf import get_token
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.api.config.settings import jeongseongwon_review_env as review
from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.core.models.user import user_internal_username


MODULE = "apps.api.config.settings.jeongseongwon_review"


def isolated_env():
    return {
        **{key: os.environ[key] for key in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if key in os.environ},
        **review.RESOURCE_ENV,
        "DJANGO_SETTINGS_MODULE": MODULE,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_DEFAULT_REGION": "ap-northeast-2",
        "SECRET_KEY": secrets.token_urlsafe(48),
        "CDN_HLS_SIGNING_SECRET": secrets.token_urlsafe(32),
        "MESSAGING_TENANT_BINDING_KEY": secrets.token_urlsafe(32),
        "R2_ENDPOINT": f"https://{'0' * 32}.r2.cloudflarestorage.com",
        "R2_ACCESS_KEY": secrets.token_hex(16), "R2_SECRET_KEY": secrets.token_hex(32),
        "DB_HOST": "127.0.0.1", "DB_PASSWORD": secrets.token_urlsafe(32), "DB_SSL_MODE": "require",
        "SOLAPI_MOCK": "true",
    }


class ReviewStartupContractTests(SimpleTestCase):
    def test_dev_encoder_requires_exact_batch_resources_and_authenticated_cache(self):
        env = {
            **isolated_env(), "REDIS_HOST": "master.academy-jsw-review.abcdef.apn2.cache.amazonaws.com",
            "REDIS_PORT": "6379", "REDIS_DB": "0", "REDIS_TLS": "true", "REDIS_PASSWORD": secrets.token_hex(32),
            "VIDEO_BATCH_JOB_QUEUE": review.VIDEO_QUEUE, "VIDEO_BATCH_JOB_DEFINITION": review.VIDEO_DEFINITION + ":2",
        }
        review.validate_review_environment(env)
        for key, value in (("REDIS_TLS", "false"), ("REDIS_PASSWORD", ""), ("REDIS_HOST", "127.0.0.1"),
                           ("VIDEO_BATCH_JOB_QUEUE", ""), ("VIDEO_BATCH_JOB_DEFINITION", review.VIDEO_DEFINITION)):
            with self.subTest(key=key), self.assertRaises(ImproperlyConfigured):
                review.validate_review_environment({**env, key: value})

    def test_worker_settings_resolve_only_the_dedicated_resources(self):
        env = {
            **isolated_env(), "DJANGO_SETTINGS_MODULE": MODULE + "_worker", "DB_PORT": "6432",
            "DB_SSL_MODE": "verify-full", "PGSSLROOTCERT": "/review-client-tls/root.crt",
            "CDN_HLS_BASE_URL": review.ORIGIN + "/media", "VIDEO_BATCH_JOB_QUEUE": "",
            "VIDEO_BATCH_JOB_DEFINITION": "", "WORKER_TYPE": "TOOLS",
        }
        code = """
import django
django.setup()
from django.conf import settings as s
assert s.AI_QUOTA_REQUIRED_TENANT_ID == 12 and s.AI_QUOTA_ENFORCEMENT_ENABLED
assert s.AI_QUOTA_LIMITS['problem_studio_transcription'] == {'daily': 5, 'monthly': 30}
assert s.AI_SQS_QUEUE_NAME_LITE.endswith('-jsw-review-ai') and s.TOOLS_SQS_QUEUE_NAME.endswith('-jsw-review-tools')
assert 'apps.domains.fees' in s.INSTALLED_APPS and 'rest_framework' not in s.INSTALLED_APPS
"""
        result = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        for key, bad in (("DB_HOST", "shared"), ("CDN_HLS_BASE_URL", "https://cdn.hakwonplus.com"),
                         ("OPENAI_API_KEY", "unwanted"), ("TOOLS_SQS_QUEUE_NAME", "other")):
            with self.subTest(key=key):
                result = subprocess.run([sys.executable, "-B", "-c", "from django.conf import settings; print(settings.DEBUG)"],
                                        env={**env, key: bad}, capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)

    def test_packaged_wsgi_and_deploy_checks_use_dedicated_settings(self):
        # A fresh interpreter exercises the WSGI entry before URL imports can cache base settings.
        code = """
from apps.api.config.wsgi import application
from django.conf import settings as s
from django.core.checks import run_checks
from apps.api.config.settings import jeongseongwon_review_env as r
assert s.SETTINGS_MODULE == 'apps.api.config.settings.jeongseongwon_review'
assert s.DATABASES['default']['NAME'] == r.RESOURCE_ENV['DB_NAME']
assert s.DATABASES['default']['USER'] == r.RESOURCE_ENV['DB_USER']
assert s.DATABASES['default']['OPTIONS']['sslmode'] == 'require'
assert s.R2_STORAGE_BUCKET == s.R2_AI_BUCKET == s.R2_VIDEO_BUCKET == s.R2_ADMIN_BUCKET == s.R2_EXCEL_BUCKET == r.BUCKET
assert s.ALLOWED_HOSTS == [r.HOST] and s.CSRF_TRUSTED_ORIGINS == s.CORS_ALLOWED_ORIGINS == [r.ORIGIN]
assert s.SESSION_COOKIE_SECURE and s.CSRF_COOKIE_SECURE and not s.SESSION_COOKIE_DOMAIN and not s.CSRF_COOKIE_DOMAIN
assert not s.VIDEO_BATCH_JOB_QUEUE and not s.VIDEO_BATCH_JOB_DEFINITION and s.BILLING_EXEMPT_TENANT_IDS == {12}
assert s.TOOLS_SQS_QUEUE_NAME == r.RESOURCE_ENV['TOOLS_SQS_QUEUE_NAME'] and not s.TOSS_AUTO_BILLING_ENABLED
assert s.CDN_HLS_BASE_URL == r.ORIGIN + '/media' and not s.R2_PUBLIC_BASE_URL
assert not s.DEBUG and not s.CORS_ALLOW_ALL_ORIGINS and not s.USE_X_FORWARDED_HOST
issues = [i.id for i in run_checks(include_deployment_checks=True) if i.id not in ('security.W005', 'security.W021')]
assert not issues, issues
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", code], env=isolated_env(), capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])

    def test_shared_or_unset_environment_fails_closed(self):
        good = isolated_env()
        for key in review.RESOURCE_ENV:
            with self.subTest(missing=key), self.assertRaisesMessage(ImproperlyConfigured, key):
                review.validate_review_environment({k: v for k, v in good.items() if k != key})
        invalid = {
            "DB_NAME": "academy_api_development", "DB_USER": "academy_api_development_app",
            "R2_ADMIN_BUCKET": "academy-development-artifacts", "R2_REGION": "us-east-1",
            "R2_BUCKET": "unscoped", "R2_ENDPOINT": "https://wrong.example/",
            "TOOLS_SQS_QUEUE_NAME": "academy-v1-development-tools", "REDIS_HOST": "shared.example",
            "DB_SSL_MODE": "prefer", "SECRET_KEY": "weak", "CDN_HLS_SIGNING_SECRET": good["SECRET_KEY"],
            "R2_ACCESS_KEY": "", "DB_PASSWORD": "", "SOLAPI_MOCK": "false", "SENTRY_DSN": "fake",
            "SOLAPI_API_SECRET": "fake", "VAPID_PRIVATE_KEY": "fake", "AWS_ROOT_ACCESS_KEY_ID": "fake",
            "AWS_SECRET_ACCESS_KEY": "fake", "OPENAI_API_KEY": "fake", "TOSS_PAYMENTS_SECRET_KEY": "fake",
            "TOSS_AUTO_BILLING_ENABLED": "true", "BILLING_POPBILL_MODE": "production",
            "R2_PUBLIC_BASE_URL": "https://public.example", "VIDEO_BATCH_JOB_QUEUE": "shared",
            "JSW_REVIEW_PROXY_IP": "0.0.0.0",
        }
        for key, value in invalid.items():
            with self.subTest(invalid=key), self.assertRaisesMessage(ImproperlyConfigured, key):
                review.validate_review_environment({**good, key: value})


class ReviewRequestBoundaryTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with patch.dict(os.environ, isolated_env(), clear=True):
            profile = import_module(MODULE)
        # Keep the test database and no-network adapters. Use the profile's actual HTTP pipeline.
        fields = (
            "MIDDLEWARE", "ALLOWED_HOSTS", "USE_X_FORWARDED_HOST", "SECURE_PROXY_SSL_HEADER",
            "SECURE_SSL_REDIRECT", "SECURE_HSTS_SECONDS", "JSW_REVIEW_PROXY_IP",
            "TENANT_HEADER_CODE_ALLOWED_HOSTS", "TENANT_BYPASS_PATH_PREFIXES", "TRUSTED_PROXY_CIDRS",
            "BILLING_EXEMPT_TENANT_IDS", "CORS_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGIN_REGEXES",
            "SESSION_COOKIE_NAME", "CSRF_COOKIE_NAME", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE",
            "CSRF_TRUSTED_ORIGINS",
        )
        config = override_settings(**{key: getattr(profile, key) for key in fields}, BILLING_TEST_BYPASS_SUBSCRIPTION=False)
        config.enable()
        cls.addClassCleanup(config.disable)

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(id=12, name="QA review", code=review.TENANT_CODE)
        cls.domain = TenantDomain.objects.create(tenant=cls.tenant, host=review.HOST, is_primary=False)
        cls.other = Tenant.objects.create(name="QA unrelated", code="qa-other")
        for tenant in (cls.tenant, cls.other):
            user = get_user_model().objects.create_user(
                username=user_internal_username(tenant, "qa-teacher"),
                password="qa-password", tenant=tenant, must_change_password=False,
            )
            TenantMembership.ensure_active(tenant=tenant, user=user, role="teacher")

    def setUp(self):
        self.client = APIClient(HTTP_HOST=review.HOST, HTTP_X_FORWARDED_PROTO="https", REMOTE_ADDR="127.0.0.1")

    def test_program_login_me_refresh_and_reopen_with_host_bound_tenant(self):
        program = self.client.get("/api/v1/core/program/", {"tenant": review.TENANT_CODE}, HTTP_X_TENANT_CODE=review.TENANT_CODE)
        self.assertEqual(program.status_code, 200)
        self.assertEqual(program["X-Tenant-Id"], "12")
        self.assertIn("max-age=", program["Strict-Transport-Security"])
        login = self.client.post("/api/v1/token/", {
            "username": "qa-teacher", "password": "qa-password", "tenant_code": self.other.code,
        }, format="json")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(AccessToken(login.data["access"])["tenant_id"], 12)
        refresh = self.client.post("/api/v1/token/refresh/", {"refresh": login.data["refresh"]}, format="json")
        self.assertEqual(refresh.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.data['access']}")
        me = self.client.get("/api/v1/core/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me["X-Tenant-Code"], review.TENANT_CODE)
        self.assertEqual(self.client.get("/api/v1/core/me/")["X-Tenant-Id"], "12")

    def test_other_session_cannot_rotate_on_review_origin(self):
        token = RefreshToken.for_user(get_user_model().objects.get(tenant=self.other))
        token["tenant_id"] = self.other.pk
        token["token_version"] = 0
        response = self.client.post("/api/v1/token/refresh/", {"refresh": str(token)}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access", response.data)

    def test_session_write_requires_own_https_origin_and_csrf_token(self):
        session = APIClient(enforce_csrf_checks=True, HTTP_HOST=review.HOST, HTTP_X_FORWARDED_PROTO="https", REMOTE_ADDR="127.0.0.1")
        session.force_login(get_user_model().objects.get(tenant=self.tenant))
        seed = RequestFactory().get("/")
        token = get_token(seed)
        session.cookies["__Host-academy-review-csrf"] = seed.META["CSRF_COOKIE"]
        url = "/api/v1/core/me/first-login-guide/complete/"
        self.assertEqual(session.post(url, HTTP_ORIGIN=review.ORIGIN).status_code, 403)
        self.assertEqual(session.post(url, HTTP_ORIGIN="https://else.example", HTTP_X_CSRFTOKEN=token).status_code, 403)
        self.assertIn(session.post(url, HTTP_ORIGIN=review.ORIGIN, HTTP_X_CSRFTOKEN=token).status_code, (200, 204))

    def test_unmapped_inactive_or_wrong_domain_denies_even_matching_selectors(self):
        for change in ({"is_active": False}, {"is_active": True, "tenant": self.other}, {"host": "old.example"}):
            with self.subTest(change=list(change)):
                TenantDomain.objects.filter(pk=self.domain.pk).update(**change)
                response = self.client.get("/api/v1/core/program/?tenant=" + review.TENANT_CODE, HTTP_X_TENANT_CODE=review.TENANT_CODE)
                self.assertIn(response.status_code, (403, 404))
                self.assertNotIn("X-Tenant-Code", response)

    def test_other_header_query_proxy_and_platform_requests_are_rejected(self):
        for path in (
            "/api/v1/landing-public/resources/?tenant=qa-other",
            "/api/v1/media/review-stream/1/?tenant=qa-other&tenant=" + review.TENANT_CODE,
            "/api/v1/core/program/?tenant_id=999", "/api/v1/core/program/?tenant_code=qa-other",
            "/api/v1/core/og-meta/?hostname=qa-other",
            "/api/v1/core/dev/dashboard/", "/api/v1/internal/video/backlog/", "/admin/",
            "/api/v1/core/tenants/", "/api/v1/billing/webhooks/toss/", "/api/v1/billing/card/register/prepare/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get("/api/v1/token/", HTTP_X_TENANT_CODE=self.other.code).status_code, 404)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        for headers in (
            {"HTTP_HOST": "xn--oj4bo6fugp3an0c.com"}, {"HTTP_X_FORWARDED_HOST": "localhost"},
            {"REMOTE_ADDR": "192.0.2.42"}, {"HTTP_X_FORWARDED_PROTO": "http"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get("/healthz", **headers).status_code, 400)


class ReviewPreflightTests(TestCase):
    def test_default_settings_never_check_a_resource(self):
        with self.assertRaisesMessage(CommandError, "dedicated review settings"):
            call_command("check_jsw_review_runtime", production_db="qa-fixture")

    def test_role_denial_precedes_resource_checks_and_own_resources_are_read_only(self):
        tenant = Tenant.objects.create(id=12, code=review.TENANT_CODE, name="QA review")
        TenantDomain.objects.create(host=review.HOST, tenant=tenant, is_primary=False)
        command = "apps.core.management.commands.check_jsw_review_runtime"
        identity = (review.RESOURCE_ENV["DB_NAME"], review.RESOURCE_ENV["DB_USER"], False, False, False, True, False)
        queue_settings = {key: val for key, val in review.RESOURCE_ENV.items() if "SQS" in key}
        with (
            override_settings(SETTINGS_MODULE=MODULE, **queue_settings),
            patch(command + ".connection") as db, patch(command + ".boto3.client") as client,
        ):
            cursor = db.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (*identity[:4], True, *identity[5:])
            with self.assertRaisesMessage(CommandError, "role isolation"):
                call_command("check_jsw_review_runtime", production_db="qa-fixture")
            client.assert_not_called()
            cursor.fetchone.return_value = identity
            call_command("check_jsw_review_runtime", production_db="qa-fixture")
            client.return_value.head_bucket.assert_called_once_with(Bucket=review.BUCKET)
            checked_queues = {item.kwargs["QueueName"] for item in client.return_value.get_queue_url.call_args_list}
            self.assertEqual(checked_queues, set(queue_settings.values()))
            Tenant.objects.create(code="qa-unrelated", name="QA fixture")
            with self.assertRaisesMessage(CommandError, "one review academy"):
                call_command("check_jsw_review_runtime", production_db="qa-fixture")
