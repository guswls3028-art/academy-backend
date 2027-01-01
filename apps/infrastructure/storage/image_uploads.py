"""Per-document PNG uploads. Segmentation can load without the storage SDK."""
import logging
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)


class _ImageUploads:
    def __init__(self):
        self.client = None


_current: ContextVar[_ImageUploads | None] = ContextVar("r2_image_uploads", default=None)


@contextmanager
def image_upload_batch():
    """Reuse a connection pool until this document finishes or fails."""
    batch = _ImageUploads()
    token = _current.set(batch)
    try:
        yield
    finally:
        _current.reset(token)
        if batch.client is not None:
            try:
                batch.client.close()
            except Exception:
                # A pool cleanup failure must not invalidate an acknowledged upload.
                logger.warning("R2_IMAGE_CLIENT_CLOSE_FAILED")


def storage_upload_client(create, *, content_type, timeout_seconds):
    batch = _current.get()
    if batch is None or content_type != "image/png" or timeout_seconds is not None:
        return create(timeout_seconds=timeout_seconds)
    if batch.client is None:
        batch.client = create(timeout_seconds=None)
    return batch.client
