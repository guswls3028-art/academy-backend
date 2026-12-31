"""Compare one independently identified quick-grade scope without running recovery."""
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from apps.domains.progress.models import PendingHomeworkProgress, ProgressPolicy, SessionProgress
from apps.domains.progress.services.session_calculator import SessionProgressCalculator
from apps.support.progress.session_calculator_dependencies import current_scored_session, homework_score_passed


class Command(BaseCommand):
    help = "Read-only comparison of one SCORE homework pass flag after a rollback."

    def add_arguments(self, parser):
        for name in ("tenant", "session", "enrollment"):
            parser.add_argument(f"--{name}-id", type=int, required=True)

    def handle(self, *args, **options):
        scope = {key: options[key] for key in ("tenant_id", "session_id", "enrollment_id")}
        if any(type(value) is not int or not 0 < value < 2**63 for value in scope.values()):
            raise CommandError("Invalid homework comparison scope")
        outermost = not connection.in_atomic_block
        with transaction.atomic():
            if outermost and connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            session = current_scored_session(**scope)
            if session is None:
                raise CommandError("No eligible homework comparison scope")
            policy = ProgressPolicy.objects.filter(lecture_id=session.lecture_id).first()
            if (not policy or policy.homework_pass_type != ProgressPolicy.HomeworkPassType.SCORE
                    or not SessionProgressCalculator.homework_in_range(session, policy)):
                raise CommandError("No applicable SCORE policy")
            if PendingHomeworkProgress.objects.filter(**scope).exists():
                raise CommandError("Homework progress revision pending")
            enrollment_id = scope["enrollment_id"]
            actual = SessionProgress.objects.filter(
                session=session, enrollment_id=enrollment_id,
            ).values_list("homework_passed", flat=True).first()
            if actual is None:
                raise CommandError("Homework projection missing")
            if actual != homework_score_passed(enrollment_id=enrollment_id, session=session):
                raise CommandError("Homework pass flag mismatch")
        self.stdout.write("homework_passed=matched")
