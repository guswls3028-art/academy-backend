"""AI Job 진행률/상태 전용 endpoint (Redis 우선, Redis 없을 때 DB 폴백)"""
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember
from apps.domains.ai.redis_status_cache import get_job_status_from_redis
from academy.adapters.db.django.repositories_ai import get_job_model_for_status
from academy.adapters.cache.redis_progress_adapter import RedisProgressAdapter
from apps.domains.ai.services.job_access import can_read_course_import, user_can_read_job, user_can_read_ppt_job


class JobProgressView(APIView):
    """Job 진행률/상태 조회 (Redis 우선, 없으면 DB 폴백으로 완료 상태 반환)"""

    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    def get(self, request, job_id: str):
        """GET /api/v1/jobs/{job_id}/progress/"""
        tenant = getattr(request, "tenant", None)

        if not tenant:
            return Response(
                {"detail": "tenant가 필요합니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tenant_id = str(tenant.id)

        # ✅ Redis에서 상태 조회 (Tenant 네임스페이스)
        cached_status = get_job_status_from_redis(tenant_id, job_id)

        if not cached_status:
            # Redis가 아직 warm-up 전이거나 TTL이 비어도 DB가 상태 SSOT다.
            # PENDING까지 폴백해야 워커 cold start 동안 UI가 UNKNOWN/0%로 멈춰 보이지 않는다.
            job_model = get_job_model_for_status(job_id, tenant_id)
            if job_model:
                if (not user_can_read_job(user=request.user, tenant=tenant, job_type=job_model.job_type)
                        or not can_read_course_import(user=request.user, job=job_model)):
                    return Response(
                        {"detail": "해당 job을 찾을 수 없습니다."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                if job_model.job_type == "ppt_generation" and not user_can_read_ppt_job(user=request.user, job=job_model):
                    return Response(
                        {"detail": "해당 job을 찾을 수 없습니다."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                from apps.domains.ai.services.job_status_response import build_job_status_response
                response_data = build_job_status_response(
                    job_model,
                    include_excel_credentials=job_model.job_type == "excel_parsing",
                )
                # progress API 형식에 맞게 status만 상위로 (프론트가 status로 완료 판단)
                return Response({
                    "job_id": job_id,
                    "job_type": response_data.get("job_type"),
                    "status": job_model.status,
                    "progress": response_data.get("progress"),
                    "result": response_data.get("result"),
                    "error_message": getattr(job_model, "error_message", None) or response_data.get("error_message"),
                })
            # 진행 중이거나 미존재: UNKNOWN
            return Response(
                {"status": "UNKNOWN", "message": "진행 상태를 확인할 수 없습니다."},
                status=status.HTTP_200_OK,
            )

        job_status = cached_status.get("status")
        if not user_can_read_job(
            user=request.user,
            tenant=tenant,
            job_type=cached_status.get("job_type"),
        ):
            return Response(
                {"detail": "해당 job을 찾을 수 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        excel_job = None
        if cached_status.get("job_type") == "excel_parsing":
            # The cache intentionally contains neither the actor nor credentials.
            excel_job = get_job_model_for_status(job_id, tenant_id, job_type="excel_parsing")
            if not excel_job or not can_read_course_import(user=request.user, job=excel_job):
                return Response({"detail": "해당 job을 찾을 수 없습니다."}, status=status.HTTP_404_NOT_FOUND)
        ppt_job = None
        if cached_status.get("job_type") == "ppt_generation":
            ppt_job = get_job_model_for_status(job_id, tenant_id, job_type="ppt_generation")
            if not ppt_job or not user_can_read_ppt_job(user=request.user, job=ppt_job):
                return Response(
                    {"detail": "해당 job을 찾을 수 없습니다."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        # ✅ 진행률은 Redis에서 조회 (tenant_id 전달 필수)
        progress = None
        if job_status == "RUNNING":
            progress_adapter = RedisProgressAdapter()
            progress = progress_adapter.get_progress(job_id, tenant_id=tenant_id)

        response_data = {
            "job_id": job_id,
            "job_type": cached_status.get("job_type"),
            "status": job_status,
            "progress": progress,
        }

        if job_status in ["DONE", "FAILED", "REJECTED_BAD_INPUT", "FALLBACK_TO_GPU", "REVIEW_REQUIRED"]:
            if excel_job and job_status == "DONE":
                from apps.domains.ai.services.job_status_response import build_job_status_response

                response_data["result"] = build_job_status_response(
                    excel_job, include_excel_credentials=True,
                ).get("result")
            elif ppt_job and job_status == "DONE":
                from apps.domains.ai.services.job_status_response import build_job_status_response

                response_data["result"] = build_job_status_response(ppt_job).get("result")
            elif "result" in cached_status:
                response_data["result"] = cached_status["result"]
            # status_for_exception 정책상 Lite/Basic 실패가 status=DONE으로 마킹돼도
            # error_message는 항상 노출해 silent-timeout(프론트 무한 폴링)을 방지.
            err = cached_status.get("error_message")
            if err:
                response_data["error_message"] = err

        return Response(response_data)
