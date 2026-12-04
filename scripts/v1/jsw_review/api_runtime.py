"""Launch the sealed API behind the authenticated, loopback-only review connector."""

import hmac
import json
import os
import re
import time

HOST = "dev.xn--oj4bo6fugp3an0c.com"
ORIGIN = "origin-jsw-review.xn--oj4bo6fugp3an0c.com"


def application(upstream, token):
    def dispatch(env, respond):
        proof = env.pop("HTTP_X_JSW_REVIEW_ORIGIN_TOKEN", "")
        if (
            env.get("REMOTE_ADDR") != "127.0.0.1"
            or env.get("HTTP_HOST") != ORIGIN
            or not re.fullmatch("[a-f0-9]{64}", proof)
            or not hmac.compare_digest(proof, token)
        ):
            respond("403 Forbidden", [("Content-Length", "0"), ("Cache-Control", "no-store")])
            return [b""]
        for key in list(env):
            if key.startswith(("HTTP_X_FORWARDED_", "HTTP_CF_")) or key in ("HTTP_FORWARDED", "HTTP_X_REAL_IP"):
                del env[key]
        env.update(HTTP_HOST=HOST, SERVER_NAME=HOST, SERVER_PORT="443", HTTP_X_FORWARDED_PROTO="https")
        env["wsgi.url_scheme"] = "https"
        return upstream(env, respond)

    return dispatch


def configure():
    from apps.api.config.settings.jeongseongwon_review_env import RESOURCE_ENV

    os.environ.update(RESOURCE_ENV)
    for variable, keys in (
        ("JSW_APP_KEYS", {"SECRET_KEY", "CDN_HLS_SIGNING_SECRET", "MESSAGING_TENANT_BINDING_KEY"}),
        ("JSW_R2_KEYS", {"R2_ENDPOINT", "R2_ACCESS_KEY", "R2_SECRET_KEY"}),
    ):
        values = json.loads(os.environ.pop(variable))
        os.environ.update({key: values[key] for key in keys})
    os.environ.update(
        DB_HOST="127.0.0.1",
        DB_PORT="6432",
        DB_SSL_MODE="verify-full",
        PGSSLROOTCERT="/review-client-tls/root.crt",
        SOLAPI_MOCK="true",
        DJANGO_SETTINGS_MODULE="apps.api.config.settings.jeongseongwon_review",
        JSW_REVIEW_PROXY_IP="127.0.0.1",
    )


def main():
    configure()
    import django
    from django.core.management import call_command
    from django.db import connection, OperationalError
    from django.db.migrations.executor import MigrationExecutor

    django.setup()
    for attempt in range(25):
        try:
            connection.ensure_connection()
            break
        except OperationalError:
            if attempt == 24:
                raise
            time.sleep(1)
    call_command("check_jsw_review_runtime", production_db=os.environ["PRODUCTION_DB_NAME"])
    import psycopg2

    # Even a valid client login cannot pick another upstream on this proxy.
    for database in dict.fromkeys(
        ("template1", "postgres", "academy_api_development", os.environ["PRODUCTION_DB_NAME"])
    ):
        try:
            conn = psycopg2.connect(
                host="127.0.0.1",
                port=6432,
                dbname=database,
                user=os.environ["DB_USER"],
                password=os.environ["DB_PASSWORD"],
                sslmode="verify-full",
                connect_timeout=4,
            )
        except psycopg2.OperationalError as exc:
            if "no such database" not in str(exc).lower():
                raise RuntimeError("Unexpected database denial mode") from None
        else:
            conn.close()
            raise RuntimeError("Unexpected alternate database access")
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    if os.environ.get("JSW_REVIEW_ACTION") == "migrate":
        from django.db.migrations.operations.models import CreateModel

        if plan:
            if len(plan) != 1 or (plan[0][0].app_label, plan[0][0].name, plan[0][1]) != (
                "results",
                "0027_review_exam_report",
                False,
            ):
                raise RuntimeError("A migration outside the reviewed exam report is pending.")
            ops = plan[0][0].operations
            if len(ops) != 1 or not isinstance(ops[0], CreateModel) or ops[0].name != "ReviewExamReportProfile":
                raise RuntimeError("Unexpected schema operation.")
            call_command("migrate", interactive=False, verbosity=1)
        from apps.domains.results.models import ReviewExamReportProfile

        print(
            "Dedicated migration complete; report table verified.", ReviewExamReportProfile.objects.count(), flush=True
        )
        return
    if plan:
        raise RuntimeError("Dedicated database requires migration before launch.")
    connection.close()
    print("Verified review runtime, database allowlist and migrations.", flush=True)
    from django.core.wsgi import get_wsgi_application
    from gunicorn.app.base import BaseApplication

    token = os.environ.pop("JSW_ORIGIN_TOKEN")
    if not re.fullmatch("[0-9a-f]{64}", token):
        raise ValueError("Invalid origin proof configuration.")

    class Server(BaseApplication):
        def load_config(self):
            for key, value in dict(
                bind="127.0.0.1:8080",
                workers=1,
                worker_class="gthread",
                threads=4,
                keepalive=120,
                timeout=90,
                forwarded_allow_ips="",
                accesslog=None,
                errorlog="-",
                worker_tmp_dir="/tmp",
                control_socket_disable=True,
            ).items():
                self.cfg.set(key, value)

        def load(self):
            return application(get_wsgi_application(), token)

    Server().run()


if __name__ == "__main__":
    main()
