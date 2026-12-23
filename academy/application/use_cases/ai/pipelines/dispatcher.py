# apps/worker/ai_worker/ai/pipelines/dispatcher.py
from __future__ import annotations

from typing import Any, Dict

from apps.shared.contracts.ai_job import AIJob
from apps.shared.contracts.ai_result import AIResult

from academy.adapters.ai.config import AIConfig
from academy.adapters.ai.ocr.tesseract import tesseract_ocr
from academy.adapters.ai.detection.segment_dispatcher import (
    begin_pdf_seg_scope,
    cleanup_registered_pdf_seg_tmp_dirs,
)
from academy.adapters.ai.handwriting.detector import analyze_handwriting
from academy.adapters.ai.embedding.service import get_embeddings
from academy.adapters.ai.problem.generator import generate_problem_from_ocr
from academy.application.use_cases.ai.pipelines.homework_video_analyzer import analyze_homework_video
from academy.application.use_cases.ai.pipelines.excel_handler import handle_excel_parsing_job
from academy.application.use_cases.ai.pipelines.excel_export_handler import (
    handle_attendance_excel_export,
    handle_staff_excel_export,
)
from academy.application.use_cases.ai.pipelines.ppt_handler import handle_ppt_generation_job
from academy.adapters.ai.utils.image_resizer import resize_if_large, imread_exif_aware
from academy.adapters.ai.storage.downloader import cleanup_tmp_for_path, download_to_tmp
import logging

logger = logging.getLogger(__name__)


def _is_pdf_path(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read(5) == b"%PDF-":
                return True
    except Exception:
        pass
    return str(path).lower().endswith(".pdf")


def _load_omr_image_bgr(local_path: str, *, packet=None) -> tuple[Any, Dict[str, Any]]:
    """Load an OMR upload as BGR. Single-page PDFs are rendered at 300 DPI."""
    if _is_pdf_path(local_path):
        from academy.adapters.tools.pymupdf_renderer import PdfDocument
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        with PdfDocument(local_path) as doc:
            page_count = doc.page_count()
            if packet is not None:
                from academy.adapters.ai.omr.packet import verify_packet
                verify_packet(doc, packet)
            elif page_count != 1:
                raise ValueError("OMR PDF must contain exactly one page")
            pil_img = doc.render_page(0, dpi=300)
        arr = np.array(pil_img.convert("RGB"))
        return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR), {
            "input_format": "pdf",
            "pdf_page_count": page_count,
            "render_dpi": 300,
        }

    if packet is not None:
        raise ValueError("답안지 묶음은 PDF여야 합니다.")
    return imread_exif_aware(local_path), {"input_format": "image"}


def _upload_omr_aligned_preview(
    *,
    image_bgr: Any,
    job: AIJob,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Store the aligned OMR page as a derived preview image.

    The original upload stays immutable for audit, but operations UI should show
    the normalized A4 page that the detector actually graded. This also keeps
    BBox coordinates in the manual-review workspace aligned with the displayed
    image.
    """
    try:
        import io
        import re

        import cv2  # type: ignore

        from apps.infrastructure.storage.r2 import upload_fileobj_to_r2

        tenant_id_raw = payload.get("tenant_id") or job.tenant_id
        submission_id_raw = payload.get("submission_id") or job.source_id
        tenant_id = int(tenant_id_raw)
        submission_id = int(submission_id_raw)

        ok, encoded = cv2.imencode(
            ".jpg",
            image_bgr,
            [cv2.IMWRITE_JPEG_QUALITY, 88],
        )
        if not ok:
            return {}

        job_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job.id or "job"))[:96]
        key = f"tenants/{tenant_id}/ai/submissions/{submission_id}/aligned/{job_slug}.jpg"
        upload_fileobj_to_r2(
            fileobj=io.BytesIO(encoded.tobytes()),
            key=key,
            content_type="image/jpeg",
        )
        h, w = image_bgr.shape[:2]
        return {
            "aligned_image_key": key,
            "aligned_image_size": {"width": int(w), "height": int(h)},
        }
    except Exception:
        logger.exception("OMR aligned preview upload failed | job_id=%s", job.id)
        return {}


# 구간별 진행률 기록 함수 (공통)
def _record_progress(
    job_id: str,
    step: str,
    percent: int,
    step_index: int | None = None,
    step_total: int | None = None,
    step_name_display: str | None = None,
    step_percent: int | None = None,
    tenant_id: str | None = None,  # ✅ 추가: tenant_id 전달
) -> None:
    """Redis 진행률 기록 (우하단 실시간 프로그래스바용). 구간별 진행률 지원."""
    try:
        from academy.adapters.cache.redis_progress_adapter import RedisProgressAdapter
        extra = {"percent": percent}
        if step_index is not None and step_total is not None:
            extra.update({
                "step_index": step_index,
                "step_total": step_total,
                "step_name": step,
                "step_name_display": step_name_display or step,
                "step_percent": step_percent if step_percent is not None else 100,
            })
        # ✅ tenant_id 전달 (tenant namespace 키 사용)
        tenant_id_str = str(tenant_id) if tenant_id else None
        RedisProgressAdapter().record_progress(job_id, step, extra, tenant_id=tenant_id_str)
    except Exception as e:
        logger.debug("Redis progress record skip: %s", e)


def handle_ai_job(job: AIJob) -> AIResult:
    # download_to_tmp가 만든 mkdtemp 부모 디렉터리 + segment_questions_multipage가
    # 만든 pdf-seg-* 디렉터리들을 finally에서 일괄 제거.
    # 정리 누락 시 워커 인스턴스 디스크가 점진적으로 가득 차 연쇄 실패 발생.
    local_path: str | None = None
    explanation_local_path: str | None = None
    begin_pdf_seg_scope()

    # 워커 tenant context binding — 다운스트림 OCR/임베딩의 ai_usage 누적 + CloudWatch
    # tenant 차원 메트릭에 사용. 워커는 jobs를 순차 처리하므로 finally에서 명시적 clear
    # 필수 (다음 job으로 leak 방지).
    _bound_tenant_for_ctx = None
    _payload_for_ctx: Dict[str, Any] = job.payload or {}
    _tenant_id_for_ctx = _payload_for_ctx.get("tenant_id") or job.tenant_id or None
    if _tenant_id_for_ctx:
        try:
            from apps.core.models import Tenant
            from apps.core.tenant.context import set_current_tenant
            _t = Tenant.objects.filter(id=int(_tenant_id_for_ctx)).first()
            if _t:
                set_current_tenant(_t)
                _bound_tenant_for_ctx = _t
        except Exception:
            logger.debug("worker tenant context bind failed", exc_info=True)

    try:
        # ✅ tenant_id 추출 (payload 우선, 없으면 job.tenant_id)
        payload: Dict[str, Any] = job.payload or {}
        tenant_id = str(payload.get("tenant_id") or job.tenant_id or "") if (payload.get("tenant_id") or job.tenant_id) else None
        
        # 작업 분기: type / task / job_type 으로 EXCEL_PARSING vs AI 작업 분리
        job_type_lower = (job.type or "").strip().lower()
        if job_type_lower == "excel_parsing":
            return handle_excel_parsing_job(job)
        if job_type_lower == "attendance_excel_export":
            return handle_attendance_excel_export(job)
        if job_type_lower == "staff_excel_export":
            return handle_staff_excel_export(job)
        if job_type_lower == "ppt_generation":
            return handle_ppt_generation_job(job)
        if job_type_lower == "problem_studio_package":
            from apps.domains.tools.problem_studio.worker import handle_problem_studio_package_job
            return handle_problem_studio_package_job(job)
        if job_type_lower == "problem_studio_transcription":
            from academy.application.use_cases.ai.pipelines.problem_studio_transfer_handler import (
                handle_problem_studio_transfer_job,
            )
            return handle_problem_studio_transfer_job(job)
        if job_type_lower == "problem_review_analysis":
            from apps.domains.tools.problem_review.worker import (
                handle_problem_review_analysis_job,
            )
            return handle_problem_review_analysis_job(job)
        if job_type_lower == "teacher_draft":
            from academy.application.use_cases.ai.pipelines.teacher_draft import handle_teacher_draft
            return handle_teacher_draft(job)
        if job_type_lower == "teacher_problem_explanation":
            from academy.application.use_cases.ai.pipelines.teacher_problem_explanation import (
                handle_teacher_problem_explanation_job,
            )
            return handle_teacher_problem_explanation_job(job)

        # Matchup index exam (download 불필요 — DB에서 직접 읽음)
        if job.type == "matchup_index_exam":
            from academy.application.use_cases.ai.pipelines.matchup_index_exam import (
                run_matchup_index_exam,
            )
            return run_matchup_index_exam(
                job=job,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        # Matchup manual index (수동 크롭 problem → OCR + 임베딩)
        # download_url 불필요 — payload.image_key로 직접 R2 접근.
        if job.type == "matchup_manual_index":
            from academy.application.use_cases.ai.pipelines.matchup_manual_index import (
                run_matchup_manual_index,
            )
            return run_matchup_manual_index(
                job=job,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        # Matchup public cleanup (문항 이미지 공개본 정리)
        # download_url 불필요 — document_id 기준으로 DB/R2에서 직접 처리.
        if job.type == "matchup_public_cleanup":
            from academy.application.use_cases.ai.pipelines.matchup_public_cleanup import (
                run_matchup_public_cleanup,
            )
            return run_matchup_public_cleanup(
                job=job,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        cfg = AIConfig.load()

        if job.type == "omr_grading":
            from apps.domains.submissions.services.omr_worker_source import sign_current_omr_source
            download_url = sign_current_omr_source(job)
        else:
            download_url = payload.get("download_url")
        if not download_url:
            return AIResult.failed(job.id, "download_url missing")

        # 다운로드 단계 (모든 작업 공통)
        _record_progress(job.id, "downloading", 10, step_index=1, step_total=1, step_name_display="다운로드", step_percent=0, tenant_id=tenant_id)
        try:
            local_path = download_to_tmp(download_url=download_url, job_id=str(job.id))
        except Exception as exc:
            if job.type != "omr_grading":
                raise
            # HTTP errors can include the entire presigned URL.
            logger.warning("OMR download failed | job_id=%s error_type=%s", job.id, type(exc).__name__)
            return AIResult.failed(job.id, "OMR original download failed")
        _record_progress(job.id, "downloading", 10, step_index=1, step_total=1, step_name_display="다운로드", step_percent=100, tenant_id=tenant_id)

        # --------------------------------------------------
        # OCR
        # --------------------------------------------------
        if job.type == "ocr":
            engine = (payload.get("engine") or cfg.OCR_ENGINE or "auto").lower()

            if engine == "tesseract":
                r = tesseract_ocr(local_path)
            elif engine == "google":
                from academy.adapters.ai.ocr.google import google_ocr

                r = google_ocr(local_path)
            else:
                try:
                    from academy.adapters.ai.ocr.google import google_ocr

                    r = google_ocr(local_path)
                    if not r.text.strip():
                        r = tesseract_ocr(local_path)
                except Exception:
                    r = tesseract_ocr(local_path)

            return AIResult.done(
                job.id,
                {"text": r.text, "confidence": r.confidence},
            )

        # --------------------------------------------------
        # Question segmentation (PDF 시험지 문항 분할 + 해설 인식)
        # --------------------------------------------------
        if job.type == "question_segmentation":
            filename = str(payload.get("filename") or "").lower()
            if filename.endswith((".hwp", ".hwpx")):
                from academy.application.use_cases.ai.pipelines.hwp_question_pipeline import (
                    run_hwp_question_pipeline,
                )
                return run_hwp_question_pipeline(
                    job=job,
                    local_path=local_path,
                    payload=payload,
                    tenant_id=tenant_id,
                    record_progress=_record_progress,
                )
            from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import (
                run_pdf_question_pipeline,
            )
            primary_result = run_pdf_question_pipeline(
                job=job,
                local_path=local_path,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )
            if primary_result.status != "DONE":
                return primary_result
            from academy.application.use_cases.ai.pipelines.paired_source_pipeline import (
                attach_paired_source_results,
            )

            return attach_paired_source_results(
                job=job,
                primary_result=primary_result,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        # --------------------------------------------------
        # Handwriting analysis
        # --------------------------------------------------
        if job.type == "handwriting_analysis":
            scores = analyze_handwriting(local_path)
            return AIResult.done(job.id, scores)

        # --------------------------------------------------
        # Embedding
        # --------------------------------------------------
        if job.type == "embedding":
            texts = payload.get("texts") or []
            batch = get_embeddings(list(texts))
            return AIResult.done(
                job.id,
                {"backend": batch.backend, "vectors": batch.vectors},
            )

        # --------------------------------------------------
        # Problem generation
        # --------------------------------------------------
        if job.type == "problem_generation":
            ocr_text = payload.get("ocr_text") or ""
            parsed = generate_problem_from_ocr(ocr_text)
            return AIResult.done(
                job.id,
                {
                    "body": parsed.body,
                    "choices": parsed.choices,
                    "answer": parsed.answer,
                    "difficulty": parsed.difficulty,
                    "tag": parsed.tag,
                    "summary": parsed.summary,
                    "explanation": parsed.explanation,
                },
            )

        # --------------------------------------------------
        # Homework video analysis (숙제 검사)
        # --------------------------------------------------
        if job.type == "homework_video_analysis":
            # 4단계: 다운로드(완료), 프레임추출, 분석, 완료
            frame_stride = int(payload.get("frame_stride") or 10)
            min_frame_count = int(payload.get("min_frame_count") or 30)
            use_key_frames = payload.get("use_key_frames", True)  # 기본값: 키 프레임 사용
            max_pages = int(payload.get("max_pages") or 10)
            processing_timeout = int(payload.get("processing_timeout") or 60)
            
            _record_progress(job.id, "extracting", 30, step_index=2, step_total=4, step_name_display="프레임추출", step_percent=0, tenant_id=tenant_id)
            
            # analyze_homework_video 내부에서 진행률 콜백을 받도록 수정 필요하지만,
            # 일단 단계별로만 표시
            analysis = analyze_homework_video(
                video_path=local_path,
                frame_stride=frame_stride,
                min_frame_count=min_frame_count,
                use_key_frames=use_key_frames,
                max_pages=max_pages,
                processing_timeout=processing_timeout,
            )
            _record_progress(job.id, "extracting", 50, step_index=2, step_total=4, step_name_display="프레임추출", step_percent=100, tenant_id=tenant_id)
            _record_progress(job.id, "analyzing", 70, step_index=3, step_total=4, step_name_display="분석", step_percent=100, tenant_id=tenant_id)
            _record_progress(job.id, "done", 100, step_index=4, step_total=4, step_name_display="완료", step_percent=100, tenant_id=tenant_id)
            return AIResult.done(job.id, analysis)

        # --------------------------------------------------
        # OMR grading (meta-aware) - production final
        # --------------------------------------------------
        if job.type == "omr_grading":
            """
            payload options (recommended):
              - mode: "scan" | "photo" | "auto" (default auto)
              - question_count: 10|20|30 (required if template_fetch is used)
              - template_meta: dict (inject meta directly; no API call)
              - template_fetch:
                    {
                      "base_url": "...",
                      "cookie": "...",
                      "bearer_token": "...",
                      "worker_token": "...",
                      "timeout": 10
                    }

            Output contract:
              {
                "version": "v1",
                "mode": "...",
                "aligned": true|false,
                "identifier": {...},
                "answers": [...],
                "meta_used": true|false
              }
            """
            # 7단계: 다운로드(완료), 메타가져오기, 이미지로드, 정렬, ROI빌드, 식별자감지, 답안감지

            from academy.adapters.ai.omr.engine import (
                AnswerDetectConfig,
                detect_omr_answers_v7,
                prepare_omr_images,
            )
            from academy.adapters.ai.omr.warp import align_to_a4_landscape, rotate_cardinal_cw
            from academy.adapters.ai.omr.identifier import detect_identifier_v1, IdentifierConfigV1
            from apps.domains.assets.omr.services.meta_generator import build_omr_meta

            mode = str(payload.get("mode") or "auto").lower()
            if mode not in ("scan", "photo", "auto"):
                mode = "auto"

            # 1) meta 확보 — meta_generator.py가 SSOT
            _record_progress(job.id, "fetching_meta", 20, step_index=2, step_total=7, step_name_display="메타생성", step_percent=0, tenant_id=tenant_id)
            meta = payload.get("template_meta")

            if not meta:
                qc_raw = payload.get("question_count") or payload.get("mc_count")
                if qc_raw is None:
                    return AIResult.failed(job.id, "OMR question_count required")
                qc = int(qc_raw)
                nc = int(payload.get("n_choices") or 5)
                meta = build_omr_meta(question_count=qc, n_choices=nc, essay_count=0)

            _record_progress(job.id, "fetching_meta", 30, step_index=2, step_total=7, step_name_display="메타생성", step_percent=100, tenant_id=tenant_id)

            # 2) 이미지 로드 및 리사이징 — EXIF orientation 자동 보정 (휴대폰 사진 대응)
            _record_progress(job.id, "loading", 35, step_index=3, step_total=7, step_name_display="이미지로드", step_percent=0, tenant_id=tenant_id)
            try:
                packet = payload.get("verified_packet_pages")
                if packet is None:
                    img_bgr, input_meta = _load_omr_image_bgr(local_path)
                else:
                    img_bgr, input_meta = _load_omr_image_bgr(local_path, packet=packet)
            except Exception as e:
                return AIResult.failed(job.id, f"cannot read OMR input: {e}")
            if img_bgr is None:
                return AIResult.failed(job.id, "cannot read image")

            manual_rotation = int(payload.get("manual_rotation_degrees") or 0)
            if manual_rotation not in (0, 90, 180, 270):
                return AIResult.failed(job.id, "OMR manual_rotation_degrees must be 0, 90, 180, or 270")
            if manual_rotation:
                img_bgr = rotate_cardinal_cw(img_bgr, manual_rotation)
            input_meta["manual_rotation_degrees"] = manual_rotation
            
            # OMR: 식별자 버블(3.6mm)의 fill 정확도를 위해 A4 300dpi 해상도 유지
            # 다른 job type은 4MP로 제한하지만, OMR은 원본 해상도 필요
            if job.type == "omr_grading":
                img_bgr, was_resized = resize_if_large(img_bgr, max_width=4096, max_height=4096, max_megapixels=12.0)
            else:
                img_bgr, was_resized = resize_if_large(img_bgr, max_megapixels=4.0)
            _record_progress(job.id, "loading", 40, step_index=3, step_total=7, step_name_display="이미지로드", step_percent=100, tenant_id=tenant_id)

            aligned = img_bgr

            # 3) v9 정렬 (marker homography → contour warp → rotation fallback)
            _record_progress(job.id, "aligning", 45, step_index=4, step_total=7, step_name_display="정렬", step_percent=0, tenant_id=tenant_id)
            align_result = align_to_a4_landscape(image_bgr=img_bgr, meta=meta)
            aligned = align_result.image
            if mode == "photo" and not align_result.success:
                return AIResult.failed(job.id, f"alignment_failed_for_photo_mode (method={align_result.method})")
            if packet is None:
                from academy.adapters.ai.omr.packet import is_unassembled

                if is_unassembled(aligned):
                    return AIResult.failed(job.id, "여러 쪽 답안지입니다. 묶음 스캔에서 전체 쪽을 함께 등록해 주세요.")
            aligned_preview = _upload_omr_aligned_preview(
                image_bgr=aligned,
                job=job,
                payload=payload,
            )
            _record_progress(job.id, "aligning", 55, step_index=4, step_total=7, step_name_display="정렬", step_percent=100, tenant_id=tenant_id)

            # 4) identifier 감지
            _record_progress(job.id, "detecting_id", 60, step_index=4, step_total=6, step_name_display="식별자감지", step_percent=0, tenant_id=tenant_id)
            ident = detect_identifier_v1(
                image_bgr=aligned,
                meta=meta,
                cfg=IdentifierConfigV1(),
            )
            _record_progress(job.id, "detecting_id", 70, step_index=4, step_total=6, step_name_display="식별자감지", step_percent=100, tenant_id=tenant_id)

            # 5) 객관식 답안 감지 — v7 엔진 (image_bgr + meta 직접 전달)
            _record_progress(job.id, "detecting_answers", 75, step_index=5, step_total=6, step_name_display="답안감지", step_percent=0, tenant_id=tenant_id)
            omr_payload_meta = payload.get("omr") if isinstance(payload.get("omr"), dict) else {}
            answer_config = AnswerDetectConfig(
                review_faint_marks=omr_payload_meta.get("review_faint_marks") is True,
            )
            prepared_images = prepare_omr_images(image_bgr=aligned, meta=meta, config=answer_config)
            answer_results = detect_omr_answers_v7(
                image_bgr=aligned,
                meta=meta,
                config=answer_config,
                prepared_images=prepared_images,
            )
            answers = [a.to_dict() for a in answer_results]
            # Teacher score strips (Beta) are read only when the contract printed them.
            essay_scores: list = []
            try:
                if "essay_score_questions" in meta or "essay_score_layout_marks" in meta:
                    from academy.adapters.ai.omr.essay_scores import detect_additive_essay_score_marks

                    essay_scores = detect_additive_essay_score_marks(
                        meta=meta,
                        prepared_images=prepared_images,
                        alignment_confirmed=align_result.success and align_result.method != "rotation_only",
                    )
                if meta.get("essay_score_marks"):
                    from academy.adapters.ai.omr.essay_scores import (
                        STATUS_ERROR,
                        STATUS_NO_SCORE_AREA,
                        detect_essay_score_marks,
                    )

                    if not essay_scores or all(row["status"] == STATUS_NO_SCORE_AREA for row in essay_scores):
                        legacy_scores = detect_essay_score_marks(
                            image_bgr=aligned,
                            meta=meta,
                            config=answer_config,
                            prepared_images=prepared_images,
                        )
                        if not essay_scores or any(
                            row["status"] not in (STATUS_ERROR, STATUS_NO_SCORE_AREA) for row in legacy_scores
                        ):
                            essay_scores = legacy_scores
                if meta.get("allow_unsigned_essay_score_grid") and (
                    not essay_scores or all(row["status"] == "no_score_area" for row in essay_scores)
                ):
                    from academy.adapters.ai.omr.paper_essay_scores import detect_paper_essay_scores

                    paper_scores = detect_paper_essay_scores(
                        meta=meta,
                        prepared_images=prepared_images,
                        alignment_confirmed=align_result.success and align_result.method == "marker_homography",
                    )
                    if paper_scores:
                        essay_scores = paper_scores
            except Exception:  # noqa: BLE001 — never block objective grading
                logger.exception("OMR essay score read failed job=%s", job.id)
                essay_scores = []
            _record_progress(job.id, "detecting_answers", 95, step_index=5, step_total=6, step_name_display="답안감지", step_percent=100, tenant_id=tenant_id)

            _record_progress(job.id, "done", 100, step_index=6, step_total=6, step_name_display="완료", step_percent=100, tenant_id=tenant_id)
            omr_contract = payload.get("omr_contract") if isinstance(payload.get("omr_contract"), dict) else {}

            return AIResult.done(
                job.id,
                {
                    "version": str(meta.get("version") or "v9"),
                    "mode": mode,
                    "aligned": align_result.success,
                    "alignment_method": align_result.method,
                    "alignment_orientation": align_result.orientation,
                    "input_correction_rotation": align_result.input_correction_rotation,
                    "manual_rotation_degrees": manual_rotation,
                    "input": input_meta,
                    "input_image_size": {"width": int(img_bgr.shape[1]), "height": int(img_bgr.shape[0])},
                    "input_was_resized": bool(was_resized),
                    "expected_answer_count": int(payload.get("question_count") or 0),
                    "omr_contract_version": str(omr_contract.get("schema_version") or omr_payload_meta.get("contract_version") or ""),
                    "omr_contract_fingerprint": str(omr_contract.get("fingerprint") or omr_payload_meta.get("contract_fingerprint") or ""),
                    "identifier": ident,
                    "answers": answers,
                    **({"essay_scores": essay_scores} if essay_scores else {}),
                    **aligned_preview,
                },
            )

        # --------------------------------------------------
        # Matchup search QnA (학생 Q&A 사진 → 유사 문제 검색)
        # --------------------------------------------------
        if job.type == "matchup_search_qna":
            from academy.application.use_cases.ai.pipelines.matchup_search_qna import (
                run_matchup_search_qna,
            )
            return run_matchup_search_qna(
                job=job,
                local_path=local_path,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        # --------------------------------------------------
        # Matchup analysis (매치업 — 문제 분할 + OCR + 임베딩)
        # --------------------------------------------------
        if job.type == "matchup_analysis":
            from academy.application.use_cases.ai.pipelines.matchup_pipeline import (
                run_matchup_pipeline,
            )
            return run_matchup_pipeline(
                job=job,
                local_path=local_path,
                payload=payload,
                tenant_id=tenant_id,
                record_progress=_record_progress,
            )

        return AIResult.failed(job.id, f"Unsupported job type: {job.type}")

    except Exception as e:
        return AIResult.failed(job.id, str(e))
    finally:
        cleanup_tmp_for_path(local_path)
        cleanup_tmp_for_path(explanation_local_path)
        cleanup_registered_pdf_seg_tmp_dirs()
        if _bound_tenant_for_ctx is not None:
            try:
                from apps.core.tenant.context import clear_current_tenant
                clear_current_tenant()
            except Exception:  # noqa: BLE001
                pass
