"""Bounded PNG transfers for one numbered PDF. Rendering stays on the caller thread."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import logging

from boto3.s3.transfer import TransferConfig

from apps.infrastructure.storage.r2 import _get_s3_client, _storage_bucket

logger = logging.getLogger(__name__)
_TRANSFERS = 3


@contextmanager
def exam_png_uploads():
    """Drain every write before returning keys. A failed PUT invalidates only its image."""
    pending = deque()
    failed = set()
    bucket = _storage_bucket()
    transfer = TransferConfig(use_threads=False)
    client = _get_s3_client()

    def finish_one():
        key, task = pending.popleft()
        try:
            task.result()
        except Exception:
            failed.add(key)
            logger.warning("NUMBERED_PNG_UPLOAD_FAILED", exc_info=True)

    try:
        with ThreadPoolExecutor(max_workers=_TRANSFERS, thread_name_prefix="exam-png") as pool:
            def enqueue(*, fileobj, key, content_type):
                if len(pending) >= _TRANSFERS:
                    finish_one()
                # One client per document, created on the caller thread. Large
                # objects retain managed multipart handling without nested pools.
                task = pool.submit(
                    client.upload_fileobj, Fileobj=fileobj, Key=key, Bucket=bucket,
                    ExtraArgs={"ContentType": content_type}, Config=transfer,
                )
                pending.append((key, task))

            try:
                yield enqueue, failed
            finally:
                while pending:
                    finish_one()
    finally:
        try:
            client.close()
        except Exception:
            logger.warning("NUMBERED_PNG_CLIENT_CLOSE_FAILED")
