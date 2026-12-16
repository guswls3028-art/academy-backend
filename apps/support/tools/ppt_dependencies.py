"""Cross-domain dependencies for PPT generation views."""

from __future__ import annotations

from typing import Any


def dispatch_ppt_generation_job(**kwargs: Any) -> Any:
    from apps.domains.ai.gateway import dispatch_job

    return dispatch_job(**kwargs)


def batch_jobs(tenant_id, batch_id, ids):
    from apps.domains.ai.models import AIJobModel

    return AIJobModel.objects.select_related("result").filter(
        tenant_id=tenant_id, source_domain="tools_ppt_batch", source_id=batch_id,
        job_type="ppt_generation", job_id__in=ids,
    )


def republish_batch_job(job):
    from apps.domains.ai.queueing.publisher import publish_ai_job_sqs

    if not publish_ai_job_sqs(job):
        raise RuntimeError("PPT batch redelivery failed")
