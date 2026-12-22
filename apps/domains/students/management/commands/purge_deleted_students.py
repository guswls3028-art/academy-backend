"""Compatibility entry point for scheduled storage retries. Student removal is explicit only."""
from django.core.management.base import BaseCommand

from apps.support.students.lifecycle_dependencies import process_pending_submission_storage_cleanup


class Command(BaseCommand):
    help = "퇴원생은 보관하고 기존 제출 저장소 정리 요청만 재시도합니다."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, help="이전 예약 명령 호환용이며 보관 기간을 변경하지 않습니다.")
        parser.add_argument("--dry-run", action="store_true", help="저장소 정리 요청도 처리하지 않습니다.")

    def handle(self, *args, **options):
        self.stdout.write("퇴원생은 기간과 무관하게 보관합니다. 자동 영구 삭제 대상 없음.")
        if options["dry_run"]:
            return
        cleanup = process_pending_submission_storage_cleanup(limit=1000)
        self.stdout.write(
            "제출 저장소 재시도: "
            f"cleaned={cleanup.cleaned} failed={cleanup.failed} deferred={cleanup.deferred}"
        )
