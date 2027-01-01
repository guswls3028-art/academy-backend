from io import BytesIO
from threading import Barrier, Lock
from unittest.mock import Mock

import pytest

from apps.infrastructure.storage import exam_images, r2


def test_request_keeps_one_client_but_no_url_cache_or_cross_request_state(monkeypatch):
    first, timed, second, ordinary = [Mock() for _ in range(4)]
    factory = Mock(side_effect=[first, timed, second, ordinary])
    monkeypatch.setattr(r2.boto3, "client", factory)
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "synthetic")
    with pytest.raises(RuntimeError, match="cancelled"):
        with r2.storage_request():
            r2.upload_fileobj_to_r2_storage(fileobj=BytesIO(b"sample"), key="tenants/7/exams/test.pdf")
            for k in ("a", "b"):
                r2.generate_presigned_get_url_storage(key=f"tenants/7/exams/{k}")
            assert r2._get_s3_client(timeout_seconds=4) is timed
            with r2.storage_request():
                assert r2._get_s3_client() is second
            assert r2._get_s3_client() is first
            raise RuntimeError("cancelled")
    assert r2._get_s3_client() is ordinary
    assert first.upload_fileobj.call_count == 1
    assert [c.kwargs["Params"]["Key"] for c in first.generate_presigned_url.call_args_list] == [
        "tenants/7/exams/a", "tenants/7/exams/b",
    ]
    first.close.assert_called_once_with()
    second.close.assert_called_once_with()
    timed.close.assert_not_called()
    ordinary.close.assert_not_called()


def test_png_uploads_overlap_are_bounded_and_await_last_failure(monkeypatch):
    client = Mock()
    monkeypatch.setattr(exam_images, "_get_s3_client", lambda: client)
    monkeypatch.setattr(exam_images, "_storage_bucket", lambda: "synthetic")
    barrier = Barrier(3, timeout=5)
    lock = Lock()
    active = peak = 0
    completed = {}

    def upload(*, Key, Fileobj, Config, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            assert not Config.use_threads
            if int(Key) < 3:
                barrier.wait()
            if Key == "6":
                raise TimeoutError
            completed[Key] = Fileobj.read()
        finally:
            with lock:
                active -= 1

    client.upload_fileobj.side_effect = upload
    with exam_images.exam_png_uploads() as (submit, failed):
        for i in range(7):
            submit(fileobj=BytesIO(bytes([i])), key=str(i), content_type="image/png")
    assert peak == 3 and active == 0
    assert failed == {"6"} and completed == {str(i): bytes([i]) for i in range(6)}
    client.close.assert_called_once_with()
