from __future__ import annotations

import re
from typing import Any, Dict, Optional

import logging

from django.db import IntegrityError

from apps.shared.contracts.ai_job import AIJob
from apps.domains.ai.types import ensure_payload_dict, AIJobType
from apps.domains.ai.safe import safe_dispatch
from apps.domains.ai.queueing.publisher import publish_job
from academy.adapters.db.django import repositories_ai as ai_repo
from apps.domains.ai.services.tier_resolver import resolve_tier, validate_tier_for_job_type
from apps.domains.ai.services.pre_validation import validate_input_for_basic

logger = logging.getLogger(__name__)


def _is_blank(value: Optional[str]) -> bool:
    return value is None or str(value).strip() == ""


def _publish_after_commit(job: AIJob, job_model) -> None:
    """DB commit 후 SQS에 job을 publish. 실패 시 job을 FAILED로 마킹."""
    try:
        if not publish_job(job):
            raise RuntimeError("SQS publisher rejected the job")
    except Exception as e:
        logger.exception("SQS publish failed after commit: job_id=%s error=%s", job.id, e)
        try:
            if not ai_repo.job_save_failed(job_model, str(e), str(e)):
                return
        except Exception:
            logger.exception("AI_PUBLISH_FAILURE_STATE_UNCONFIRMED | job_id=%s", job.id)
            return
        _cleanup_publish_failure_artifact(job, job_model=job_model)
        _propagate_publish_failure(job_model, str(e))


def _cleanup_publish_failure_artifact(job: AIJob, *, job_model=None) -> None:
    """Delete narrowly owned uploads when a job never reaches a worker."""
    job_type = (job.type or "").strip().lower()
    payload = job.payload if isinstance(job.payload, dict) else {}
    tenant_id = str(job.tenant_id or "").strip()

    if job_type in {"teacher_draft", "teacher_problem_explanation"}:
        if job_type == "teacher_draft":
            from apps.shared.contracts.teacher_draft import owned_input

            source_key = owned_input(payload, tenant_id)
            if not source_key:
                return
        else:
            source_key = str(payload.get("source_image_key") or "").strip()
            if not tenant_id or not source_key.startswith(f"tenants/{tenant_id}/tools/problem-solver/tmp/"):
                return
        try:
            from apps.infrastructure.storage.r2 import delete_object_r2_storage

            delete_object_r2_storage(key=source_key)
        except Exception:
            logger.warning(
                "Teacher problem source cleanup failed after publish failure: job_id=%s",
                job.id,
                exc_info=True,
            )
        return

    if job_type != "excel_parsing" or job.source_domain not in ("enrollment", "students"):
        return

    file_key = str(payload.get("file_key") or "").strip()
    payload_tenant_id = str(payload.get("tenant_id") or "").strip()
    if (
        not tenant_id.isdecimal()
        or payload_tenant_id != tenant_id
        or not re.fullmatch(
            rf"excel/{re.escape(tenant_id)}/[0-9a-f]{{32}}\.xlsx",
            file_key,
        )
    ):
        return

    # A student import owns only the fresh, source-less upload bound to this
    # committed job. Other student jobs and reruns must retain their inputs.
    if job.source_domain == "students" and not (
        job.source_id is None and "lecture_id" not in payload and "session_id" not in payload
        and getattr(job_model, "job_id", None) == job.id
        and getattr(job_model, "source_domain", None) == job.source_domain
        and job_model.source_id is None and job_model.tenant_id == tenant_id
        and job_model.idempotency_key == f"excel:{file_key}"
        and job_model.payload == payload
    ):
        return

    from django.conf import settings

    expected_bucket = getattr(settings, "R2_EXCEL_BUCKET", "academy-excel")
    if str(payload.get("bucket") or "").strip() != expected_bucket:
        return

    try:
        from apps.infrastructure.storage.r2 import delete_object_r2_excel

        delete_object_r2_excel(key=file_key)
    except Exception:
        logger.warning(
            "Excel cleanup failed after publish failure: job_id=%s",
            job.id,
            exc_info=True,
        )


def _propagate_publish_failure(job_model, error_message: str) -> None:
    if (getattr(job_model, "source_domain", None), getattr(job_model, "job_type", None)) in {
        ("tools_problem_studio", "problem_studio_transcription"),
        ("exams", "question_segmentation"),
    }:
        from apps.domains.ai.callbacks import dispatch_ai_result_to_domain

        # No worker will consume this job. Release only the matching request
        # through its ordinary failure callback, preserving the original files.
        handled = dispatch_ai_result_to_domain(
            job_id=str(job_model.job_id),
            status="FAILED",
            result_payload={},
            error="queue_publish_failed",
            source_domain=job_model.source_domain,
            source_id=job_model.source_id,
        )
        if handled is False:
            logger.error(
                "AI_PUBLISH_FAILURE_CALLBACK_FAILED | job_id=%s | domain=%s",
                job_model.job_id, job_model.source_domain,
            )
        return
    if getattr(job_model, "source_domain", None) != "submissions":
        return
    try:
        submission_id = int(getattr(job_model, "source_id", "") or 0)
        tenant_id = int(getattr(job_model, "tenant_id", "") or 0)
    except (TypeError, ValueError):
        logger.warning(
            "AI publish failure propagation skipped: job_id=%s source_id=%s tenant_id=%s",
            getattr(job_model, "job_id", ""),
            getattr(job_model, "source_id", ""),
            getattr(job_model, "tenant_id", ""),
        )
        return
    if submission_id <= 0 or tenant_id <= 0:
        return

    try:
        from apps.support.submissions.failure import mark_submission_failed

        mark_submission_failed(
            submission_id,
            tenant_id=tenant_id,
            error_message=error_message or "AI publish failed",
            actor="ai.publish_after_commit",
            meta_patch={
                "ai_dispatch": {
                    "ok": False,
                    "job_type": getattr(job_model, "job_type", ""),
                    "job_id": getattr(job_model, "job_id", ""),
                    "rejection_code": "publish_failed",
                    "error": error_message or "AI publish failed",
                },
            },
        )
    except Exception:
        logger.exception(
            "AI publish failure propagation failed: job_id=%s",
            getattr(job_model, "job_id", ""),
        )


def dispatch_job(
    *,
    job_type: AIJobType,
    payload: Dict[str, Any],
    tenant_id: Optional[str] = None,
    source_domain: Optional[str] = None,
    source_id: Optional[str] = None,
    tier: Optional[str] = None,  # "lite" | "basic" | "premium"
    idempotency_key: Optional[str] = None,
    force_rerun: bool = False,
    rerun_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    AI 작업 발행
    
    Args:
        job_type: 작업 타입
        payload: 작업 페이로드
        tenant_id: Tenant ID
        source_domain: 소스 도메인
        source_id: 소스 ID
        tier: Tier ("lite" | "basic" | "premium"), 기본값: "basic"
    """
    payload = ensure_payload_dict(payload)
    if _is_blank(tenant_id):
        logger.warning(
            "AI_JOB_DISPATCH_REJECTED | job_type=%s | reason=missing_tenant_id | source_domain=%s | source_id=%s",
            job_type,
            source_domain,
            source_id,
        )
        return {
            "ok": False,
            "job_id": None,
            "type": job_type,
            "error": "tenant_id is required for AI job dispatch",
            "rejection_code": "missing_tenant_id",
        }
    if _is_blank(source_domain):
        logger.warning(
            "AI_JOB_DISPATCH_REJECTED | job_type=%s | tenant_id=%s | reason=missing_source_domain | source_id=%s",
            job_type,
            tenant_id,
            source_id,
        )
        return {
            "ok": False,
            "job_id": None,
            "type": job_type,
            "error": "source_domain is required for AI job dispatch",
            "rejection_code": "missing_source_domain",
        }
    payload_tenant_id = payload.get("tenant_id")
    if payload_tenant_id is not None and str(payload_tenant_id).strip() != str(tenant_id).strip():
        logger.warning(
            "AI_JOB_DISPATCH_REJECTED | job_type=%s | tenant_id=%s | payload_tenant_id=%s | reason=tenant_mismatch",
            job_type,
            tenant_id,
            payload_tenant_id,
        )
        return {
            "ok": False,
            "job_id": None,
            "type": job_type,
            "error": "payload tenant_id does not match dispatch tenant_id",
            "rejection_code": "tenant_mismatch",
        }
    
    # Tier 결정 (명시적 tier 또는 자동 결정)
    if not tier:
        tier = resolve_tier(
            tenant_id=tenant_id,
            job_type=job_type,
            payload=payload,
        )
    tier = tier.lower()
    if tier not in ("lite", "basic", "premium"):
        tier = "basic"
    
    # Tier와 작업 타입 호환성 검증
    if not validate_tier_for_job_type(tier, job_type):
        logger.warning(
            "Tier %s is not compatible with job_type %s, using basic",
            tier,
            job_type,
        )
        tier = "basic"

    # Pre-Validation (Lite/Basic): 거부 정책 해당 시 job 생성 없이 반환
    if tier in ("lite", "basic"):
        ok, error_message, rejection_code = validate_input_for_basic(
            tier=tier,
            job_type=job_type,
            payload=payload,
        )
        if not ok:
            logger.info(
                "ai_pre_validation_rejected tier=%s job_type=%s rejection_code=%s",
                tier,
                job_type,
                rejection_code or "unknown",
                extra={"rejection_code": rejection_code, "job_type": job_type, "tenant_id": tenant_id},
            )
            return {
                "ok": False,
                "job_id": None,
                "type": job_type,
                "error": error_message or "Validation failed",
                "rejection_code": rejection_code,
            }

    job = AIJob.new(
        type=job_type,
        payload=payload,
        tenant_id=tenant_id,
        source_domain=source_domain,
        source_id=source_id,
    )

    def _do():
        # Idempotency: 동시 요청 시 500 방지 (IntegrityError → 기존 Job 반환)
        effective_key = idempotency_key
        if effective_key and force_rerun:
            effective_key = f"{effective_key}:rerun:{job.id}"

        if effective_key:
            try:
                job_model = ai_repo.job_create(
                    job_id=job.id,
                    job_type=job.type,
                    payload=job.payload,
                    status="PENDING",
                    tier=tier,
                    tenant_id=tenant_id,
                    source_domain=source_domain,
                    source_id=source_id,
                    idempotency_key=effective_key,
                    force_rerun=force_rerun,
                    rerun_reason=(rerun_reason or ""),
                )
            except IntegrityError:
                job_model = ai_repo.job_get_by_idempotency_key(effective_key)
                return {"ok": True, "job_id": str(job_model.job_id), "type": job_model.job_type}
        else:
            job_model = ai_repo.job_create(
                job_id=job.id,
                job_type=job.type,
                payload=job.payload,
                status="PENDING",
                tier=tier,
                tenant_id=tenant_id,
                source_domain=source_domain,
                source_id=source_id,
            )

        # SQS publish는 DB commit 후에 실행 (race condition 방지)
        # 워커가 SQS 메시지를 받았을 때 DB에 AIJob row가 이미 있어야 한다.
        from django.db import transaction as _txn
        _txn.on_commit(lambda: _publish_after_commit(job, job_model))

        return {"ok": True, "job_id": job.id, "type": job.type}

    return safe_dispatch(_do, fallback={"ok": False, "job_id": job.id, "type": job.type})
