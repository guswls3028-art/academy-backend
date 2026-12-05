"""Run only the mock gateway with the ordinary queue, receipts and ledger."""


def dispatch_scheduled(stop):
    import logging
    from django.db import close_old_connections
    from apps.domains.messaging.scheduled import process_due_notifications

    while not stop.wait(20):
        close_old_connections()
        try:
            process_due_notifications(batch_size=25)
        except Exception as exc:
            logging.getLogger("review.messaging").error("REVIEW_MESSAGING_DISPATCH_FAILED %s", type(exc).__name__)
        finally:
            close_old_connections()


def main():
    import os
    import threading
    from django.conf import settings
    from apps.domains.messaging.solapi_mock import MockSolapiMessageService
    from apps.worker.messaging_worker.config import load_config
    from apps.worker.messaging_worker import sqs_main

    if (
        os.environ.get("SOLAPI_MOCK") != "true"
        or os.environ.get("JSW_WORKER_KIND") != "messaging"
        or settings.MESSAGING_COMMON_OWNER_TENANT_ID != 12
        or settings.SOLAPI_KAKAO_PF_ID != "development-mock-pfid"
    ):
        raise RuntimeError("Dedicated messaging requires the isolated mock channel.")
    os.environ.update(
        OWNER_TENANT_ID="12",
        TEST_TENANT_ID="-1",
        SOLAPI_SENDER=settings.SOLAPI_SENDER,
        SOLAPI_KAKAO_PF_ID=settings.SOLAPI_KAKAO_PF_ID,
    )
    if not isinstance(sqs_main._get_solapi_client(load_config()), MockSolapiMessageService):
        raise RuntimeError("Unexpected messaging provider.")
    stop = threading.Event()
    poller = threading.Thread(target=dispatch_scheduled, args=(stop,), name="review-notification-schedule", daemon=True)
    poller.start()
    try:
        raise SystemExit(sqs_main.main())
    finally:
        stop.set()
        poller.join(timeout=15)


main()
