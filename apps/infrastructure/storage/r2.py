# ==============================================================================
# PATH: apps/infrastructure/storage/r2.py
#
# PURPOSE:
# - API 서버 전용 R2(S3) 접근 레이어
# - AI/Video: R2_AI_BUCKET, R2_VIDEO_BUCKET
# - Storage(인벤토리): R2_STORAGE_BUCKET — upload / copy / delete / presign
# ==============================================================================

from __future__ import annotations

from contextlib import contextmanager
from contextvars import Context, ContextVar
import logging
from typing import Callable
from urllib.parse import quote

import boto3
from django.conf import settings

from apps.infrastructure.storage.image_uploads import storage_upload_client


_request_clients = ContextVar("r2_request_clients", default=None)


@contextmanager
def storage_request():
    """Reuse the transport for one synchronous request, never URLs or object data."""
    clients = []
    token = _request_clients.set(clients)
    try:
        yield
    finally:
        _request_clients.reset(token)
        for client in clients:
            try:
                client.close()
            except Exception:
                logging.getLogger(__name__).warning("R2_REQUEST_CLIENT_CLOSE_FAILED")


def storage_read_context() -> Context:
    """Borrow the current request's initialized client until its readers have joined.

    Do not copy Django, tenant or database context into an I/O thread. The signing
    caller owns the client and closes it after the readers exit.
    """
    ctx = Context()
    clients = _request_clients.get()
    if clients:
        ctx.run(_request_clients.set, [clients[0]])
    return ctx


def _get_s3_client(*, timeout_seconds: int | None = None):
    clients = _request_clients.get() if timeout_seconds is None else None
    if clients:
        return clients[0]
    kwargs = {}
    if timeout_seconds is not None:
        from botocore.config import Config

        kwargs["config"] = Config(
            connect_timeout=min(5, timeout_seconds),
            read_timeout=timeout_seconds,
            retries={"max_attempts": 2, "mode": "standard"},
        )
    client = boto3.client(
        "s3",
        endpoint_url=settings.R2_ENDPOINT or None,
        aws_access_key_id=settings.R2_ACCESS_KEY or None,
        aws_secret_access_key=settings.R2_SECRET_KEY or None,
        region_name=getattr(settings, "R2_REGION", "auto"),
        **kwargs,
    )
    if clients is not None:
        clients.append(client)
    return client


# ---------------------------------------------------------------------
# Upload (AI 버킷 — 기존)
# ---------------------------------------------------------------------

def upload_fileobj_to_r2(
    *,
    fileobj,
    key: str,
    content_type: str | None = None,
    timeout_seconds: int | None = None,
    single_put_max_bytes: int | None = None,
) -> None:
    """
    Django UploadedFile -> R2 업로드 (AI 버킷)

    single_put_max_bytes: boto3 기본 multipart_threshold(8MB)는 timeout_seconds가
    적용하는 요청당 경계를 우회한다 -- 8MB를 넘는 파일은 CreateMultipartUpload +
    UploadPart(들) + CompleteMultipartUpload로 쪼개져 여러 요청이 되고, 각 요청이
    개별적으로 timeout_seconds 안에 들어도 합산 시간이 호출자의 상위 타임아웃(예:
    클라이언트의 90초 대기)을 넘을 수 있다. 호출자가 자신의 최대 파일 크기를 안다면
    그보다 큰 값을 넘겨 항상 단일 PUT으로 강제한다 (academy/adapters/video/r2_uploader.py의
    upload_directory와 동일 패턴).
    """
    s3 = _get_s3_client(timeout_seconds=timeout_seconds)
    extra_kwargs = {}
    if single_put_max_bytes is not None:
        from boto3.s3.transfer import TransferConfig

        extra_kwargs["Config"] = TransferConfig(
            multipart_threshold=single_put_max_bytes,
            use_threads=False,
        )
    s3.upload_fileobj(
        Fileobj=fileobj,
        Bucket=settings.R2_AI_BUCKET,
        Key=key,
        ExtraArgs={
            "ContentType": content_type or "application/octet-stream"
        },
        **extra_kwargs,
    )


def read_ai_submission(*, key: str, limit: int) -> bytes:
    """Read a previously authorized, bounded AI submission. Never return a bucket URL."""
    from contextlib import closing

    response = _get_s3_client(timeout_seconds=8).get_object(
        Bucket=settings.R2_AI_BUCKET, Key=key, Range=f"bytes=0-{limit}",
    )
    with closing(response["Body"]) as body:
        data = body.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("Invalid submission size")
    return data


def delete_object_r2_ai(*, key: str, timeout_seconds: int | None = None) -> None:
    """Delete one object from the AI bucket."""
    s3 = _get_s3_client(timeout_seconds=timeout_seconds)
    s3.delete_object(Bucket=settings.R2_AI_BUCKET, Key=key)


def _excel_bucket():
    return getattr(settings, "R2_EXCEL_BUCKET", "academy-excel")


def upload_fileobj_to_r2_excel(
    *,
    fileobj,
    key: str,
    content_type: str | None = None,
) -> None:
    """
    Django UploadedFile -> R2 엑셀 버킷 업로드.
    워커 EXCEL_PARSING job이 동일 버킷에서 다운로드하므로 R2_EXCEL_BUCKET 일치 필요.
    """
    s3 = _get_s3_client()
    s3.upload_fileobj(
        Fileobj=fileobj,
        Bucket=_excel_bucket(),
        Key=key,
        ExtraArgs={
            "ContentType": content_type or "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        },
    )


def delete_object_r2_excel(*, key: str) -> None:
    """Delete one rejected or errored Excel dispatch upload."""
    s3 = _get_s3_client()
    s3.delete_object(Bucket=_excel_bucket(), Key=key)


def generate_presigned_get_url_excel(
    *,
    key: str,
    expires_in: int = 3600,
    filename: str | None = None,
    content_type: str | None = None,
) -> str:
    """R2 엑셀 버킷 presigned GET URL (다운로드용)."""
    s3 = _get_s3_client()
    params = {
        "Bucket": _excel_bucket(),
        "Key": key,
    }
    if filename:
        safe_name = filename.replace("\r", "").replace("\n", "").replace('"', "")
        ascii_name = safe_name if safe_name.isascii() else "download.xlsx"
        params["ResponseContentDisposition"] = (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(safe_name, safe='')}"
        )
    if content_type:
        params["ResponseContentType"] = content_type
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params=params,
        ExpiresIn=expires_in,
    )


def generate_presigned_get_url(
    *,
    key: str,
    expires_in: int = 3600,
) -> str:
    """
    R2 object presigned GET URL (AI 버킷)
    """
    s3 = _get_s3_client()
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={
            "Bucket": settings.R2_AI_BUCKET,
            "Key": key,
        },
        ExpiresIn=expires_in,
    )


# ---------------------------------------------------------------------
# Storage 버킷 (인벤토리) — R2_STORAGE_BUCKET
# ---------------------------------------------------------------------

def _storage_bucket():
    return getattr(settings, "R2_STORAGE_BUCKET", "academy-storage")


def _guess_content_type(key: str, fallback: str | None = None) -> str:
    """파일 확장자로 MIME 타입을 추정. application/octet-stream 대신 정확한 타입 반환."""
    import mimetypes
    guessed, _ = mimetypes.guess_type(key)
    return guessed or fallback or "application/octet-stream"


def upload_fileobj_to_r2_storage(
    *,
    fileobj,
    key: str,
    content_type: str | None = None,
    timeout_seconds: int | None = None,
) -> None:
    """Django UploadedFile -> R2 Storage 버킷 업로드."""
    s3 = storage_upload_client(_get_s3_client, content_type=content_type, timeout_seconds=timeout_seconds)
    resolved_type = content_type or _guess_content_type(key)
    s3.upload_fileobj(
        Fileobj=fileobj,
        Bucket=_storage_bucket(),
        Key=key,
        ExtraArgs={
            "ContentType": resolved_type
        },
    )


def put_small_storage_object(*, key: str, fileobj) -> None:
    """A bounded single PUT leaves no multipart sessions on worker interruption."""
    _get_s3_client(timeout_seconds=15).put_object(
        Bucket=_storage_bucket(), Key=key, Body=fileobj, ContentType="application/octet-stream",
    )


def generate_presigned_get_url_storage(
    *,
    key: str,
    expires_in: int = 3600,
    filename: str | None = None,
    content_type: str | None = None,
) -> str:
    """R2 Storage 버킷 presigned GET URL.

    filename/content_type를 지정하면 ResponseContentDisposition,
    ResponseContentType이 presigned URL에 포함되어 브라우저가 올바른
    MIME 타입과 파일명으로 다운로드합니다.
    보안 제품이 application/octet-stream을 malware로 분류하는 것을 방지합니다.
    """
    s3 = _get_s3_client()
    params: dict = {
        "Bucket": _storage_bucket(),
        "Key": key,
    }
    if filename:
        safe_name = "".join(char for char in filename if ord(char) >= 32 and ord(char) != 127).replace('"', "").replace("\\", "_")
        disposition = f'attachment; filename="{safe_name if safe_name.isascii() else "download"}"'
        if not safe_name.isascii():
            disposition += f"; filename*=UTF-8''{quote(safe_name, safe='')}"
        params["ResponseContentDisposition"] = disposition
    if content_type:
        params["ResponseContentType"] = content_type
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params=params,
        ExpiresIn=expires_in,
    )


def copy_object_r2_storage(*, source_key: str, dest_key: str) -> None:
    """
    R2 내부 복사 (Copy & Delete 이동 시 사용, 대역폭 비용 없음).
    같은 버킷 내 copy_object.
    """
    s3 = _get_s3_client()
    bucket = _storage_bucket()
    s3.copy_object(
        CopySource={"Bucket": bucket, "Key": source_key},
        Bucket=bucket,
        Key=dest_key,
    )


def delete_object_r2_storage(
    *,
    key: str,
    timeout_seconds: int | None = None,
) -> None:
    """R2 Storage 버킷에서 객체 삭제. 이동 성공 확인 후에만 호출."""
    s3 = _get_s3_client(timeout_seconds=timeout_seconds)
    s3.delete_object(Bucket=_storage_bucket(), Key=key)


def get_object_bytes_r2_storage(
    *,
    key: str,
    max_bytes: int | None = None,
    timeout_seconds: int | None = None,
) -> bytes | None:
    """R2 Storage 버킷에서 객체 바이트 직접 가져오기. 없으면 None.

    OCR 영구 캐시 등 짧은 JSON 결과 fetch 용도. 큰 파일은 presign + HTTP 사용.
    """
    from botocore.exceptions import ClientError
    s3 = _get_s3_client(timeout_seconds=timeout_seconds)
    try:
        resp = s3.get_object(Bucket=_storage_bucket(), Key=key)
        body = resp["Body"]
        try:
            if max_bytes is not None and int(resp.get("ContentLength") or 0) > max_bytes:
                return None
            data = body.read(max_bytes + 1 if max_bytes is not None else None)
            if max_bytes is not None and len(data) > max_bytes:
                return None
            return data
        finally:
            body.close()
    except ClientError as err:
        code = (err.response.get("Error") or {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def copy_storage_object_to_file(*, key: str, destination, max_bytes: int) -> int:
    """Copy a bounded storage object into an open file without buffering it in RAM."""
    response = _get_s3_client(timeout_seconds=10).get_object(Bucket=_storage_bucket(), Key=key)
    body = response["Body"]
    try:
        size = int(response["ContentLength"])
        if size <= 0 or size > max_bytes:
            raise ValueError("Storage object outside print archive size limit.")
        written = 0
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            written += len(chunk)
            if written > size:
                raise ValueError("Storage object exceeds its reported length.")
            destination.write(chunk)
        if written != size:
            raise IOError("Incomplete storage object.")
        return written
    finally:
        body.close()


def head_object_r2_storage(*, key: str) -> tuple[bool, int]:
    """객체 존재 여부 및 크기(bytes)."""
    from botocore.exceptions import ClientError
    s3 = _get_s3_client()
    try:
        resp = s3.head_object(Bucket=_storage_bucket(), Key=key)
        return True, int(resp.get("ContentLength") or 0)
    except ClientError as err:
        code = (err.response.get("Error") or {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return False, 0
        raise


# ---------------------------------------------------------------------
# Video 버킷 (R2_VIDEO_BUCKET) — raw/HLS 삭제
# ---------------------------------------------------------------------

def _video_bucket():
    return getattr(settings, "R2_VIDEO_BUCKET", "academy-video")


def sum_size_under_prefix_r2_video(*, prefix: str) -> tuple[int, int]:
    """
    Video 버킷에서 prefix 아래 모든 객체의 (총 바이트, 객체 수) 반환.
    페이지네이션 자동 처리. 대용량 prefix는 시간이 오래 걸릴 수 있음 — 호출측에서 캐시 권장.
    """
    s3 = _get_s3_client()
    bucket = _video_bucket()
    total_bytes = 0
    total_objects = 0
    continuation_token = None
    while True:
        list_kw = {"Bucket": bucket, "MaxKeys": 1000, "Prefix": prefix}
        if continuation_token:
            list_kw["ContinuationToken"] = continuation_token
        resp = s3.list_objects_v2(**list_kw)
        for obj in resp.get("Contents") or []:
            total_bytes += int(obj.get("Size") or 0)
            total_objects += 1
        if not resp.get("IsTruncated"):
            break
        continuation_token = resp.get("NextContinuationToken")
    return total_bytes, total_objects


def delete_object_r2_video(*, key: str) -> None:
    """R2 Video 버킷에서 객체 1건 삭제 (raw 등)."""
    s3 = _get_s3_client()
    s3.delete_object(Bucket=_video_bucket(), Key=key)


def delete_prefix_r2_video(
    *,
    prefix: str,
    on_batch_deleted: Callable[[int], None] | None = None,
) -> int:
    """
    R2 Video 버킷에서 prefix 아래 모든 객체 일괄 삭제 (HLS 등).
    delete_objects 최대 1000건씩 배치 처리.
    on_batch_deleted(total_deleted): 배치 삭제 직후 호출 (visibility 연장 등, 장시간 삭제 대비).
    Returns:
        삭제한 객체 수.
    """
    s3 = _get_s3_client()
    bucket = _video_bucket()
    total_deleted = 0
    continuation_token = None
    list_page = 1000
    delete_batch = 1000

    while True:
        list_kw = {"Bucket": bucket, "MaxKeys": list_page, "Prefix": prefix}
        if continuation_token:
            list_kw["ContinuationToken"] = continuation_token
        resp = s3.list_objects_v2(**list_kw)
        contents = resp.get("Contents") or []
        if not contents:
            if not resp.get("IsTruncated"):
                break
            continuation_token = resp.get("NextContinuationToken")
            continue
        keys = [{"Key": obj["Key"]} for obj in contents]
        for i in range(0, len(keys), delete_batch):
            batch = keys[i : i + delete_batch]
            s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
            total_deleted += len(batch)
            if callable(on_batch_deleted):
                on_batch_deleted(total_deleted)
        if not resp.get("IsTruncated"):
            break
        continuation_token = resp.get("NextContinuationToken")

    return total_deleted


# ---------------------------------------------------------------------
# Admin 버킷 (R2_ADMIN_BUCKET) — 테넌트 로고 등
# ---------------------------------------------------------------------

def _admin_bucket():
    return getattr(settings, "R2_ADMIN_BUCKET", "academy-admin")


def upload_fileobj_to_r2_admin(
    *,
    fileobj,
    key: str,
    content_type: str | None = None,
    content_disposition: str | None = None,
) -> None:
    """Django UploadedFile -> R2 Admin 버킷 업로드 (테넌트 로고 등)."""
    s3 = _get_s3_client()
    extra_args = {"ContentType": content_type or "application/octet-stream"}
    if content_disposition is not None:
        extra_args["ContentDisposition"] = content_disposition
    s3.upload_fileobj(
        Fileobj=fileobj,
        Bucket=_admin_bucket(),
        Key=key,
        ExtraArgs=extra_args,
    )


def delete_object_r2_admin(*, key: str) -> None:
    """Delete one exact private admin object key; callers own authorization."""
    _get_s3_client().delete_object(Bucket=_admin_bucket(), Key=key)


def get_admin_object_bytes(
    *,
    key: str,
    max_bytes: int | None = None,
    timeout_seconds: int | None = None,
) -> tuple[bytes, str] | None:
    """R2 Admin 버킷 객체를 직접 읽고 ``(bytes, content_type)``을 반환한다.

    테넌트 로고처럼 작고 이미 인증된 내부 객체를 presigned HTTP로 다시
    가져오지 않아도 되는 서버 렌더링 경로에서 사용한다. 객체가 없거나
    ``max_bytes``를 넘으면 ``None``을 반환한다.
    """
    from botocore.exceptions import ClientError

    s3 = _get_s3_client(timeout_seconds=timeout_seconds)
    try:
        resp = s3.get_object(Bucket=_admin_bucket(), Key=key)
        body = resp["Body"]
        try:
            if max_bytes is not None and int(resp.get("ContentLength") or 0) > max_bytes:
                return None
            data = body.read(max_bytes + 1 if max_bytes is not None else None)
            if max_bytes is not None and len(data) > max_bytes:
                return None
            content_type = str(resp.get("ContentType") or "application/octet-stream")
            return data, content_type
        finally:
            body.close()
    except ClientError as err:
        code = (err.response.get("Error") or {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def get_admin_object_public_url(*, key: str) -> str | None:
    """
    Admin 버킷 객체의 공개 URL.
    R2_ADMIN_PUBLIC_BASE_URL이 설정된 경우에만 반환 (없으면 None → presigned 사용).
    """
    base = getattr(settings, "R2_ADMIN_PUBLIC_BASE_URL", "") or ""
    base = (base or "").strip().rstrip("/")
    if not base:
        return None
    return f"{base}/{key}" if key else base


def resolve_admin_logo_url(*, logo_key: str | None = None, logo_url: str | None = None) -> str | None:
    """
    Admin 버킷 로고용 조회 URL. 공개 도메인이 비디오 버킷과 겹쳐 404 나는 경우를 피하기 위해
    항상 presigned URL을 반환. logo_key 우선, 없으면 logo_url에서 tenant-logos/ 경로 추출 후 presign.
    """
    if logo_key:
        return generate_presigned_get_url_admin(key=logo_key, expires_in=86400 * 7)
    if not logo_url:
        return None
    base = (getattr(settings, "R2_ADMIN_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    if not base or not logo_url.startswith(base + "/"):
        return logo_url
    key = logo_url[len(base) + 1 :].split("?")[0]
    if not key.startswith("tenant-logos/"):
        return logo_url
    return generate_presigned_get_url_admin(key=key, expires_in=86400 * 7)


def generate_presigned_get_url_admin(
    *,
    key: str,
    expires_in: int = 3600,
) -> str:
    """R2 Admin 버킷 presigned GET URL (공개 URL 미설정 시 로고 등 조회용)."""
    s3 = _get_s3_client()
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={
            "Bucket": _admin_bucket(),
            "Key": key,
        },
        ExpiresIn=expires_in,
    )
