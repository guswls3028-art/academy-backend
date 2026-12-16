# apps/support/messaging/management/commands/process_scheduled_notifications.py
"""
예약/지연 발송 처리 — 주기적 실행 (EventBridge 1분 주기).

send_at이 도래한 ScheduledNotification을 SQS로 전달.
"""

import logging
from django.core.management.base import BaseCommand, CommandError

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "예약 발송 대기열에서 send_at이 도래한 알림을 처리합니다."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="한 번에 처리할 최대 건수 (기본: 100)",
        )

    def handle(self, *args, **options):
        from apps.domains.messaging.scheduled import process_due_notifications
        from apps.domains.messaging.scheduler_locks import advisory_lock

        batch_size = options["batch_size"]
        with advisory_lock("messaging.process_scheduled_notifications") as acquired:
            if not acquired:
                self.stdout.write("Skipped: another scheduler is already processing scheduled notifications.")
                return
            stats = process_due_notifications(batch_size=batch_size)
            from apps.domains.messaging.retention import purge_expired_preview_tokens

            expired_preview_tokens_deleted = purge_expired_preview_tokens(
                batch_size=500,
                max_batches=1,
            )
            from apps.support.enrollment.notice_dispatch import process_registration_notices

            failed_notices = process_registration_notices(limit=batch_size)
            from apps.support.attendance.class_alerts import run_due_class_alerts

            failed_class_alerts = run_due_class_alerts()

        # Keep provider latency out of the Alimtalk admission lock.
        from apps.support.teacher_app.student_push import dispatch_student_pushes

        with advisory_lock("student.homework_push") as acquired:
            failed_pushes = dispatch_student_pushes() if acquired else 0

        if stats["processed"]:
            self.stdout.write(
                f"Processed {stats['processed']}: sent={stats['sent']}, "
                f"retried={stats['retried']}, failed={stats['failed']}"
            )
        else:
            self.stdout.write("No pending scheduled notifications.")
        if expired_preview_tokens_deleted:
            self.stdout.write(
                f"Expired preview tokens deleted: {expired_preview_tokens_deleted}"
            )
        if failed_notices:
            raise CommandError(f"Enrollment account notice admission failed for {failed_notices} recipient(s).")
        if failed_class_alerts:
            raise CommandError(f"Class attendance alert admission failed for {failed_class_alerts} teaching date(s).")
        if failed_pushes:
            raise CommandError(f"Student homework push failed for {failed_pushes} reminder(s).")
