"""Read-only pre-publication checks run inside the dedicated API image and role."""

import boto3
from botocore.config import Config
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.api.config.settings import jeongseongwon_review_env as review
from apps.core.models import Tenant, TenantDomain


class Command(BaseCommand):
    help = "Verify the dedicated Jeongseongwon review API resources without writing data."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--production-db", required=True, help="Known production DB name on the RDS server.")

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != "apps.api.config.settings.jeongseongwon_review":
            raise CommandError("Select the dedicated review settings before checking resources.")
        expected_db = review.RESOURCE_ENV["DB_NAME"]
        shared_qa = "academy_api_development"
        production = options["production_db"]
        if not production or production in (expected_db, shared_qa):
            raise CommandError("Provide the distinct production DB name from the deployment configuration.")
        with connection.cursor() as cursor:
            # pg_catalog checks ACLs locally. Do not open another database or read any tenant rows there.
            cursor.execute("""
                SELECT current_database(), current_user, r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                       OR r.rolbypassrls OR r.rolreplication,
                       has_database_privilege(current_user, %s, 'CONNECT'),
                       has_database_privilege(current_user, %s, 'CONNECT'),
                       (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()),
                       EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                FROM pg_roles r WHERE r.rolname = current_user
            """, [shared_qa, production])
            if cursor.fetchone() != (expected_db, review.RESOURCE_ENV["DB_USER"], False, False, False, True, False):
                raise CommandError("Database identity, TLS or role isolation check failed.")
        if (
            Tenant.objects.count() != 1
            or not TenantDomain.objects.filter(
                host=review.HOST, is_active=True, tenant_id=review.TENANT_ID,
                tenant__code=review.TENANT_CODE, tenant__is_active=True,
            ).exists()
        ):
            raise CommandError("Expected one review academy and its active dev domain.")

        config = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2})
        r2 = boto3.client(
            "s3", endpoint_url=settings.R2_ENDPOINT, region_name=settings.R2_REGION,
            aws_access_key_id=settings.R2_ACCESS_KEY, aws_secret_access_key=settings.R2_SECRET_KEY,
            config=config,
        )
        r2.head_bucket(Bucket=review.BUCKET)
        sqs = boto3.client("sqs", region_name=settings.AWS_REGION or settings.AWS_DEFAULT_REGION, config=config)
        queues = {
            settings.AI_SQS_QUEUE_NAME_LITE, settings.TOOLS_SQS_QUEUE_NAME,
            settings.MESSAGING_SQS_QUEUE_NAME, settings.VIDEO_SQS_QUEUE_DELETE_R2,
        }
        for name in sorted(queues):
            sqs.get_queue_url(QueueName=name)
        self.stdout.write("Review database role, TLS, tenant domain, private bucket access and four queues verified.")
