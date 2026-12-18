"""Publish the requested godmin article once, preserving all editorial changes."""
import uuid
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.core.models import Tenant
from apps.domains.landing_public.models import PublicResourceBoardAccess, PublicResourcePost
from apps.domains.landing_public.services.press import GODMIN_CODE, GODMIN_ID, validate_article_url
from apps.domains.landing_public.services.publishing import can_publish, require_publisher

ARTICLE_URL = "https://n.news.naver.com/article/382/0001311155"
TITLE = "2028 수능 통합과학, 신민 강사가 짚은 고득점 전략"
CONTENT = (
    "스포츠동아 · 2026. 12. 17.\n\n"
    "신민 선생님이 2028 수능 통합과학에 대비해 단원별 개념을 연결하고 실험 조건과 그래프를 해석하는 공부법을 소개합니다."
)
REQUEST_ID = uuid.uuid5(uuid.NAMESPACE_URL, ARTICLE_URL)


class Command(BaseCommand):
    help = "Plan or publish only the requested godmin press article. Never edit or restore existing posts."

    def add_arguments(self, parser):
        parser.add_argument("--actor-id", type=int, required=True)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        tenant = Tenant.objects.filter(pk=GODMIN_ID, code=GODMIN_CODE, is_active=True).first()
        if not tenant:
            raise CommandError("Active godmin tenant 11 not found.")
        access = PublicResourceBoardAccess.objects.filter(tenant=tenant).select_related("publisher_one", "publisher_two").first()
        if not access or not access.publisher_one or not access.publisher_two:
            raise CommandError("Two designated godmin publishers are required.")
        publishers = (access.publisher_one, access.publisher_two)
        actor = next((user for user in publishers if user.pk == options["actor_id"]), None)
        if not actor or not all(can_publish(SimpleNamespace(user=user, tenant=tenant)) for user in publishers):
            raise CommandError("Both publishers must be authorized and actor-id must match one of them.")
        validate_article_url(ARTICLE_URL)
        if options["apply"]:
            # Serialize with API publication, membership revocation and other seed attempts.
            require_publisher(SimpleNamespace(user=actor, tenant=tenant), lock=True)
        existing = PublicResourcePost.objects.filter(tenant=tenant).filter(
            Q(request_id=REQUEST_ID) | Q(article_url=ARTICLE_URL) | Q(title=TITLE)
        ).first()
        self.stdout.write(f"tenant_id={tenant.pk} actor_id={actor.pk} title={TITLE} url={ARTICLE_URL}")
        if existing:
            self.stdout.write(f"preserve id={existing.pk} status={existing.status}")
        elif not options["apply"]:
            self.stdout.write("PLAN ONLY: publish one missing article with --apply.")
        else:
            post = PublicResourcePost.objects.create(
                tenant=tenant, author=actor, author_display_name="신과함께", request_id=REQUEST_ID,
                title=TITLE, category="press", article_url=ARTICLE_URL, content=CONTENT,
            )
            self.stdout.write(f"created id={post.pk} status={post.status}")
