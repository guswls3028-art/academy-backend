"""LandingPage Config CRUD view (Public + Admin + Upload + Templates).

분리 출처: apps/core/views_landing.py:50-337 (P1 audit step 4b, 2026-05-14).

7 view:
- LandingPublicView: GET 공개 랜딩 (인증 X)
- LandingHasPublishedView: GET 게시 여부 빠른 확인
- LandingAdminView: GET/PUT draft (학원장)
- LandingPublishView: POST 게시
- LandingUnpublishView: POST 게시 중단
- LandingUploadImageView: POST 이미지 (asset 또는 초안 hero/logo/hero_slot 0-5)
- LandingTemplatesView: GET 4 template 목록
"""
from __future__ import annotations

import logging
from uuid import uuid4

from django.db import DatabaseError, transaction
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import LandingPage
from apps.core.optimistic_concurrency import StaleResourceConflict
from apps.core.permissions import TenantResolved, TenantResolvedAndStaff

from ._helpers import check_landing_admin_role
from .config_helpers import (
    TEMPLATE_META,
    backfill_missing_sections,
    default_draft_config,
    public_landing_config,
    validate_config,
)
from .images import InvalidLandingImage, normalize_image_references, resolve_image_urls

logger = logging.getLogger(__name__)


def _check_revision(data, landing, *, created=False):
    if data is None:
        return
    if not isinstance(data, dict):
        raise serializers.ValidationError({"detail": "요청 형식이 잘못되었습니다."})
    if "expected_updated_at" not in data:
        return
    expected = serializers.DateTimeField(allow_null=True).run_validation(data["expected_updated_at"])
    current = None if created else landing.updated_at
    if expected != current:
        raise StaleResourceConflict(current_updated_at=current)


def _validated_draft(config, tenant_id):
    if not isinstance(config, dict):
        raise serializers.ValidationError({"detail": "초안은 객체여야 합니다."})
    sections = config.get("sections", [])
    if not isinstance(sections, list) or any(
        not isinstance(s, dict)
        or not isinstance(s.get("type"), str)
        or not isinstance(s.get("items", []), list)
        or not isinstance(s.get("order", 0), int)
        for s in sections
    ):
        raise serializers.ValidationError({"detail": "섹션 형식을 확인해 주세요."})
    if any(
        not isinstance(config.get(key, ""), str)
        for key in ("brand_name", "tagline", "primary_color", "cta_link")
    ):
        raise serializers.ValidationError({"detail": "기본 설정의 입력 형식을 확인해 주세요."})
    try:
        config = normalize_image_references(config, tenant_id=tenant_id)
    except InvalidLandingImage:
        raise serializers.ValidationError({"detail": "이 학원에 업로드한 이미지 또는 올바른 이미지 주소를 사용해 주세요."})
    config = backfill_missing_sections(config)
    errors = validate_config(config)
    if errors:
        raise serializers.ValidationError({"detail": errors})
    return config


class LandingPublicView(APIView):
    """GET /api/v1/core/landing/public/ — 게시된 랜딩 조회 (인증 X)."""
    permission_classes = [TenantResolved]

    def get(self, request):
        tenant = request.tenant
        try:
            landing = LandingPage.objects.get(tenant=tenant)
        except LandingPage.DoesNotExist:
            return Response({"has_landing": False}, status=200)

        if not landing.is_published:
            return Response({"has_landing": False}, status=200)

        pub_config = landing.published_config or {}
        if not pub_config.get("brand_name"):
            return Response({"has_landing": False}, status=200)

        config = public_landing_config(pub_config, tenant_id=tenant.id)
        data = {
            "has_landing": True,
            "template_key": config.get("template_key", landing.template_key),
            "config": config,
        }
        if tenant.code == "tchul":
            from apps.domains.community.selectors.post_selector import count_published_student_questions

            try:
                data["qna_total"] = count_published_student_questions(tenant)
            except DatabaseError:
                # Keep the published landing available without inventing a zero.
                logger.warning("landing_qna_total_unavailable", extra={"tenant_id": tenant.pk})
        return Response(data)


class LandingHasPublishedView(APIView):
    """GET /api/v1/core/landing/has-published/ — 게시 여부 빠른 확인 (RootRedirect용)."""
    permission_classes = [TenantResolved]

    def get(self, request):
        tenant = request.tenant
        try:
            landing = LandingPage.objects.get(tenant=tenant, is_published=True)
        except LandingPage.DoesNotExist:
            return Response({"has_published": False})
        pub_config = landing.published_config or {}
        has = bool(pub_config.get("brand_name"))
        return Response({"has_published": has})


class LandingAdminView(APIView):
    """GET/PUT /api/v1/core/landing/admin/ — 전체 랜딩 설정 (학원장)."""
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not check_landing_admin_role(request):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("랜딩페이지 편집은 원장/관리자만 가능합니다.")

    def get(self, request):
        tenant = request.tenant
        landing = LandingPage.objects.filter(tenant=tenant).first()
        if landing is None:
            landing = LandingPage(
                tenant=tenant,
                draft_config=default_draft_config(tenant),
            )
        # 신규 섹션 타입은 응답에서만 보강한다. 학원장이 저장한 draft_config를
        # GET/publish 부수효과로 덮어쓰지 않는다.
        draft = resolve_image_urls(backfill_missing_sections(landing.draft_config), tenant_id=tenant.id)
        published = resolve_image_urls(landing.published_config, tenant_id=tenant.id) if landing.published_config else None

        return Response({
            "template_key": landing.template_key,
            "is_published": landing.is_published,
            "draft_config": draft,
            "published_config": published,
            "updated_at": landing.updated_at.isoformat() if landing.updated_at else None,
        })

    @transaction.atomic
    def put(self, request):
        tenant = request.tenant
        data = request.data
        if not isinstance(data, dict):
            return Response({"detail": "설정은 객체여야 합니다."}, status=400)
        template_key = data.get("template_key")
        draft = data.get("draft_config")
        if template_key and template_key not in LandingPage.TemplateKey.values:
            return Response({"detail": f"유효하지 않은 템플릿: {template_key}"}, status=400)
        if draft is not None:
            draft = _validated_draft(draft, tenant.id)

        landing, created = LandingPage.objects.select_for_update().get_or_create(
            tenant=tenant,
            defaults={"draft_config": default_draft_config(tenant)},
        )
        _check_revision(data, landing, created=created)
        fields = ["template_key", "draft_config", "updated_at"]
        if template_key:
            # Old snapshots used the mutable draft key as a fallback. Freeze it first.
            if landing.published_config and "template_key" not in landing.published_config:
                landing.published_config["template_key"] = landing.template_key
                fields.append("published_config")
            landing.template_key = template_key
        if draft is not None:
            landing.draft_config = draft
        landing.save(update_fields=fields)

        draft = resolve_image_urls(landing.draft_config, tenant_id=tenant.id)
        return Response({
            "template_key": landing.template_key,
            "is_published": landing.is_published,
            "draft_config": draft,
            "updated_at": landing.updated_at.isoformat(),
        })


class LandingPublishView(APIView):
    """POST /api/v1/core/landing/publish/ — 현재 draft를 게시."""
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not check_landing_admin_role(request):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("랜딩페이지 편집은 원장/관리자만 가능합니다.")

    def post(self, request):
        tenant = request.tenant
        try:
            landing = LandingPage.objects.get(tenant=tenant)
        except LandingPage.DoesNotExist:
            return Response({"detail": "랜딩페이지가 아직 생성되지 않았습니다."}, status=404)

        _check_revision(request.data, landing)
        if not landing.draft_config:
            return Response({"detail": "저장된 초안이 없습니다."}, status=400)

        # Render heavyweight derivatives before taking database locks. The
        # transaction below then verifies both the draft and content keys.
        revision = landing.updated_at
        original_draft = landing.draft_config
        original_template = landing.template_key
        draft_config = _validated_draft(original_draft, tenant.id)
        if not draft_config.get("brand_name", "").strip():
            return Response({"detail": "게시하려면 브랜드명을 입력해 주세요."}, status=400)
        from .views_hit_report import (
            LandingHitReportError,
            prewarm_hit_report_previews_for_landing,
            verify_prepared_hit_report_previews,
        )
        try:
            prepared_previews = prewarm_hit_report_previews_for_landing(
                tenant,
                draft_config,
            )
        except LandingHitReportError as exc:
            return Response(
                {"detail": exc.detail, "code": exc.code},
                status=exc.status_code,
            )

        with transaction.atomic():
            try:
                landing = LandingPage.objects.select_for_update().get(tenant=tenant)
            except LandingPage.DoesNotExist:
                return Response({"detail": "랜딩페이지가 아직 생성되지 않았습니다."}, status=404)

            if (
                landing.updated_at != revision
                or landing.template_key != original_template
                or landing.draft_config != original_draft
            ):
                return Response(
                    {"detail": "초안이 변경되었습니다. 다시 게시해 주세요."},
                    status=409,
                )
            try:
                verify_prepared_hit_report_previews(
                    tenant,
                    draft_config,
                    prepared_previews,
                )
            except LandingHitReportError as exc:
                return Response(
                    {"detail": exc.detail, "code": exc.code},
                    status=exc.status_code,
                )

            landing.draft_config = draft_config
            landing.save(update_fields=["draft_config", "updated_at"])
            landing.publish()
        logger.info("Landing page published: tenant=%s", tenant.id)
        return Response({
            "is_published": True,
            "template_key": landing.template_key,
            "updated_at": landing.updated_at.isoformat(),
        })


class LandingUnpublishView(APIView):
    """POST /api/v1/core/landing/unpublish/ — 게시 중단."""
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not check_landing_admin_role(request):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("랜딩페이지 편집은 원장/관리자만 가능합니다.")

    @transaction.atomic
    def post(self, request):
        tenant = request.tenant
        try:
            landing = LandingPage.objects.select_for_update().get(tenant=tenant)
        except LandingPage.DoesNotExist:
            return Response({"detail": "랜딩페이지가 아직 생성되지 않았습니다."}, status=404)

        _check_revision(request.data, landing)
        landing.unpublish()
        logger.info("Landing page unpublished: tenant=%s", tenant.id)
        return Response({
            "is_published": False,
            "updated_at": landing.updated_at.isoformat(),
        })


class LandingUploadImageView(APIView):
    """POST /api/v1/core/landing/upload-image/ — hero/logo/hero_slot 이미지 업로드 → R2."""
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not check_landing_admin_role(request):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("랜딩페이지 편집은 원장/관리자만 가능합니다.")

    def post(self, request):
        tenant = request.tenant
        file = request.FILES.get("file")
        field = request.data.get("field", "hero")

        if not file:
            return Response({"detail": "file은 필수입니다."}, status=400)
        if not (getattr(file, "content_type", "") or "").startswith("image/"):
            return Response({"detail": "이미지 파일만 업로드 가능합니다."}, status=400)
        if file.size > 5 * 1024 * 1024:
            return Response({"detail": "이미지 크기는 5MB 이하여야 합니다."}, status=400)

        ext = (file.name or "").rsplit(".", 1)[-1].lower()
        if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
            return Response({"detail": "허용되지 않는 파일 형식입니다. (PNG, JPG, GIF, WebP)"}, status=400)
        # 매직바이트 검증 — Content-Type 위장 차단.
        from apps.api.common.image_validator import is_real_image
        if not is_real_image(file):
            return Response({"detail": "이미지 파일이 손상되었거나 이미지 형식이 아닙니다."}, status=400)

        slot: int | None = None
        if field == "hero_slot":
            try:
                slot = int(request.data.get("slot", -1))
            except (TypeError, ValueError):
                return Response({"detail": "slot은 정수여야 합니다."}, status=400)
            if not (0 <= slot <= 5):
                return Response({"detail": "slot은 0~5 사이여야 합니다."}, status=400)
        elif field not in ("hero", "logo", "asset"):
            return Response({"detail": "field는 hero, logo, hero_slot, asset 중 선택해 주세요."}, status=400)

        # A published snapshot can reference any older upload, including the same slot.
        key = f"landing/{tenant.id}/assets/{uuid4().hex}.{ext}"
        from apps.infrastructure.storage import r2 as r2_storage
        r2_storage.upload_fileobj_to_r2_admin(
            fileobj=file,
            key=key,
            content_type=file.content_type or "image/png",
        )

        url = r2_storage.generate_presigned_get_url_admin(key=key, expires_in=86400 * 7)

        result = {"key": key, "url": url, "field": field}
        # The editor uses field=asset to preview an upload before saving its draft.
        if field == "asset":
            return Response(result)

        with transaction.atomic():
            landing, _ = LandingPage.objects.select_for_update().get_or_create(
                tenant=tenant,
                defaults={"draft_config": default_draft_config(tenant)},
            )
            draft = dict(landing.draft_config or {})
            if field == "hero":
                draft["hero_image_url"] = key
            elif field == "logo":
                draft["logo_url"] = key
            elif field == "hero_slot" and slot is not None:
                arr = list(draft.get("hero_images") or [])
                while len(arr) <= slot:
                    arr.append("")
                arr[slot] = key
                draft["hero_images"] = arr
            landing.draft_config = draft
            landing.save(update_fields=["draft_config", "updated_at"])

        return Response(result)


class LandingTemplatesView(APIView):
    """GET /api/v1/core/landing/templates/ — 4 template 목록 (갤러리)."""
    permission_classes = [TenantResolved]

    def get(self, request):
        return Response({"templates": TEMPLATE_META})
