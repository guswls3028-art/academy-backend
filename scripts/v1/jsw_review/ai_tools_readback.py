"""Run in the private review API task after its resource checks, using the browser's exact IDs."""

import hashlib
import json
import re
from datetime import datetime, timezone


def check_receipt(receipt, remove=False):
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
    from apps.api.config.settings import jeongseongwon_review_env as review
    from apps.core.models import Tenant
    from apps.core.models.user import user_internal_username
    from apps.domains.ai.models import AIJobModel, AIResultModel, AIUsageModel
    from apps.domains.tools.problem_studio.models import ProblemStudioConversion
    from apps.infrastructure.storage.r2 import _get_s3_client
    from libs.redis.client import get_redis_client

    marker = receipt["marker"]
    if not re.fullmatch(r"qa-jsw-ai-tools-[0-9]{13}", marker):
        raise ValueError("Invalid synthetic scenario identity.")
    tenant = Tenant.objects.get(pk=review.TENANT_ID, code=review.TENANT_CODE)
    user = get_user_model().objects.get(tenant=tenant, username=user_internal_username(tenant, "review-teacher"))
    since = datetime.fromtimestamp(int(marker.rsplit("-", 1)[1]) / 1000, tz=timezone.utc)
    conversions = ProblemStudioConversion.objects.filter(tenant=tenant, owner=user, title=marker, created_at__gte=since)
    conversion = conversions.get() if conversions.exists() else None
    if conversion and (
        (receipt.get("conversionId") and str(conversion.id) != receipt["conversionId"])
        or (receipt.get("conversionVersion") and conversion.version != receipt["conversionVersion"])
        or [s["name"] for s in conversion.source_files] != [marker + ".pdf"]
        or conversion.status in {"PENDING", "RUNNING"}
    ):
        raise RuntimeError("The exact synthetic conversion must be terminal and unmodified.")
    token_ids = receipt["tokens"]
    student_ids = receipt.get("studentTokens", [])
    if not all(re.fullmatch(r"[a-f0-9]{32}", jti) for jti in [*token_ids, *student_ids]):
        raise ValueError("Unexpected browser token ID.")
    tokens = OutstandingToken.objects.filter(user=user, jti__in=token_ids)
    if student_ids:
        student = get_user_model().objects.get(tenant=tenant, username=user_internal_username(tenant, "review-student"))
        tokens = tokens | OutstandingToken.objects.filter(user=student, jti__in=student_ids)
    jobs = []
    prefix = ""
    keys = set()
    r2 = _get_s3_client(timeout_seconds=10)
    cache = get_redis_client()
    if cache is None:
        raise RuntimeError("Dedicated cache must be reachable.")
    def storage_keys(prefix):
        pages = r2.get_paginator("list_objects_v2").paginate(Bucket=review.BUCKET, Prefix=prefix)
        return {item["Key"] for page in pages for item in page.get("Contents", ())}
    if conversion:
        prefix = f"tenants/{tenant.pk}/tools/problem-studio/conversions/{conversion.id}/"
        if not conversion.source_archive_key.startswith(prefix):
            raise ValueError("Unexpected conversion storage prefix.")
        keys.update(storage_keys(prefix))
        jobs.extend(AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_type="problem_studio_transcription",
                                              source_domain="tools_problem_studio_conversion", source_id=str(conversion.id)))
        if any(str(j.payload.get("request_user_id")) != str(user.pk) for j in jobs):
            raise ValueError("Unexpected conversion job owner.")
    ppt_id = receipt.get("pptJob")
    if ppt_id:
        ppt = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id=ppt_id, job_type="ppt_generation",
                                        created_at__gte=since, source_domain="tools").first()
        if ppt:
            if str(ppt.payload.get("owner_user_id")) != str(user.pk):
                raise ValueError("Unexpected PPT owner.")
            tmp = ppt.payload["r2_key"]
            if not re.fullmatch(r"tenants/12/tools/ppt/tmp/[0-9a-f]{12}/source\.pdf", tmp):
                raise ValueError("Unknown source PDF location.")
            keys.add(tmp)
            output = AIResultModel.objects.filter(job=ppt).values_list("payload", flat=True).first() or {}
            if output.get("r2_key"):
                if not re.fullmatch(r"tenants/12/tools/ppt/[0-9a-f]{12}\.pptx", output["r2_key"]):
                    raise ValueError("Unknown output PPT location.")
                keys.add(output["r2_key"])
            jobs.append(ppt)
    if any(job.status not in {"DONE", "FAILED", "REVIEW_REQUIRED", "REJECTED_BAD_INPUT"} for job in jobs):
        raise RuntimeError("An owned queue job is still active; retry after its terminal receipt.")
    ids = [j.job_id for j in jobs]
    scope = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id__in=ids)
    results = AIResultModel.objects.filter(job__in=scope)
    redis_keys = [key for job in ids for key in (
        f"tenant:{tenant.pk}:job:{job}:status", f"tenant:{tenant.pk}:job:{job}:progress", f"job:{job}:status",
    )]
    usage = list(AIUsageModel.objects.filter(tenant=tenant, kind="problem_studio_transcription",
                                             updated_at__gte=since).values_list("day", "count"))
    summary = {
        "scenario": marker, "jobs": sorted((j.job_id, j.job_type, j.status) for j in jobs),
        "conversions": conversions.count(), "results": results.count(), "refresh_ids": tokens.count(),
        "r2_keys": len(keys), "r2_digest": hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest(),
        "quota_rows": sorted(usage), "redis": sum(cache.exists(key) for key in redis_keys),
    }
    if receipt.get("checks", [])[-1:] == ["invalid-input-recovered-and-real-pptx-downloaded-after-reload"] and not remove:
        if (not conversion or not ppt_id or len(jobs) < 4 or len(usage) != 2 or results.count() != len(jobs)
                or any(j.status != "DONE" for j in jobs)
                or "Synthetic teacher revision" not in conversion.document["questions"][0]["prompt"]):
            raise RuntimeError("Stored job, document or quota evidence is incomplete.")
    print("REVIEW_EVIDENCE", json.dumps(summary, sort_keys=True), flush=True)
    if not remove:
        return
    expected = receipt.get("verifiedJobs")
    if sorted(ids) != sorted(expected or []) or receipt.get("verifiedR2Digest") != summary["r2_digest"]:
        raise ValueError("Cleanup scope differs from its verified evidence.")
    with transaction.atomic():
        if conversion:
            row = conversions.select_for_update().get()
            if row.version != conversion.version or row.updated_at != conversion.updated_at:
                raise RuntimeError("Synthetic conversion changed during cleanup.")
        for key in sorted(keys):
            r2.delete_object(Bucket=review.BUCKET, Key=key)
        if (prefix and storage_keys(prefix)) or any(key in storage_keys(key) for key in keys):
            raise RuntimeError("An owned R2 object remains.")
        if redis_keys:
            cache.delete(*redis_keys)
            if any(cache.exists(key) for key in redis_keys):
                raise RuntimeError("An owned job cache remains.")
        if conversion:
            row.delete()
        scope.delete()
        tokens.delete()
    if (conversions.exists() or scope.exists() or tokens.exists()
            or AIResultModel.objects.filter(job_id__in=[j.pk for j in jobs]).exists()):
        raise RuntimeError("An owned database record remains.")
    print("REVIEW_CLEANUP", marker, "owned rows/files/cache/tokens remaining=0", flush=True)
