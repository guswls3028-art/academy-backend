# ==============================================================================
# AI Worker CPU - academy-base 기반 (500 배포 + 10K 확장 대비)
# ==============================================================================
# Base = 런타임·공통 의존성만. 앱 코드·scripts는 여기서 복사.
#
# 레이어 순서 (캐시 최적화):
#   1. system deps (apt) — 거의 변경 없음
#   2. python deps (pip + requirements) — requirements 변경 시에만 재실행
#   3. ML 모델 사전 캐시 (CLIP, MiniLM) — pip 재실행 안 하면 캐시
#   4. 앱 코드 (academy, apps, libs) — 자주 변경, 캐시 무효화 영향 최소
#   5. import 검증 (academy/apps 의존)
#
# 사고(2026-04-29): COPY academy 가 모델 캐시 위에 있어 academy/ 변경 시 30분
# 빌드. 본 순서로 재배치하여 코드 변경 시 ~5분 빌드, requirements 변경 시에만
# CLIP/MiniLM 재다운로드.
# ==============================================================================

ARG BASE_IMAGE=academy-base:latest
FROM ${BASE_IMAGE} AS curl-fixed-system
ARG LIBCURL_VERSION=8.23.0-2~bpo13+1
ARG LIBNGHTTP3_VERSION=1.15.0-1~bpo13+1
ARG LIBNGTCP2_VERSION=1.22.1-1~bpo13+1
ARG LIBBROTLI_VERSION=1.1.0-2+deb13u1

ENV WORKER_TYPE=CPU

# AI Worker CPU 전용 시스템 의존성 (OCR, OpenCV 런타임) — 코드 변경과 무관.
# The clean common base has no Perl, so restore perl-base only while Debian
# configures this transaction and remove it again before the layer is sealed.
USER root
RUN printf '%s\n' 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg check-valid-until=no] https://snapshot.debian.org/archive/debian/20261205T000000Z/ trixie-backports main' \
    > /etc/apt/sources.list.d/academy-trixie-backports.list
RUN apt-get update && apt-get install -y --no-install-recommends \
    perl-base \
    libnghttp3-9="${LIBNGHTTP3_VERSION}" \
    libngtcp2-16="${LIBNGTCP2_VERSION}" \
    libngtcp2-crypto-ossl0="${LIBNGTCP2_VERSION}" \
    libcurl4t64="${LIBCURL_VERSION}" \
    libbrotli1="${LIBBROTLI_VERSION}" \
    /usr/local/share/academy/tesseract/tesseract-ocr.deb \
    /usr/local/share/academy/tesseract/libtesseract5.deb \
    tesseract-ocr-kor \
    libgl1 \
    && dpkg --configure -a \
    && test "$(dpkg-query -W -f='${Version}' libbrotli1)" = "${LIBBROTLI_VERSION}" \
    && packages="$(dpkg-query -W -f='${Package}\n')" \
    && if printf '%s\n' "$packages" | grep -qx 'libglib2.0-0t64'; then \
        dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libglib2.0-0t64)" ge "2.84.4-3~deb13u4"; \
    else \
        libs="$(ldconfig -p)" && ! printf '%s\n' "$libs" | grep -q 'libglib-2\.0\.so'; \
    fi \
    && libcurl_version="$(dpkg-query -W -f='${Version}' libcurl4t64)" \
    && libnghttp3_version="$(dpkg-query -W -f='${Version}' libnghttp3-9)" \
    && libngtcp2_version="$(dpkg-query -W -f='${Version}' libngtcp2-16)" \
    && libngtcp2_crypto_version="$(dpkg-query -W -f='${Version}' libngtcp2-crypto-ossl0)" \
    && test "$libcurl_version" = "${LIBCURL_VERSION}" \
    && test "$libnghttp3_version" = "${LIBNGHTTP3_VERSION}" \
    && test "$libngtcp2_version" = "${LIBNGTCP2_VERSION}" \
    && test "$libngtcp2_crypto_version" = "${LIBNGTCP2_VERSION}" \
    && (tesseract --version > /dev/null 2>&1 || (echo "tesseract not in PATH" && exit 1)) \
    && dpkg --purge --force-remove-essential perl-base \
    && apt-get autoremove -y --purge \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/apt/sources.list.d/academy-trixie-backports.list \
    && test -z "$(dpkg --audit)" \
    && apt-get check \
    && ! dpkg-query -W perl-base >/dev/null 2>&1 \
    && for package in perl 'perl-modules-*' 'libperl*' libdpkg-perl liberror-perl; do ! dpkg-query -W "$package" >/dev/null 2>&1; done \
    && ! command -v perl >/dev/null 2>&1 \
    && python /usr/local/bin/verify-expat.py --library libexpat.so.1 --python --package \
    && python /usr/local/bin/verify-aligned-new.py \
    && python /usr/local/bin/verify-tiff.py \
    && python /usr/local/bin/verify-krb5.py --package \
    && python /usr/local/bin/verify-sqlite.py --package \
    && python /usr/local/bin/verify-sasl.py

# opencv-python-headless deliberately has no GUI/GLib runtime dependency.
# Keep the server image on the wheel-owned runtime instead of adding the
# vulnerable system GLib package back as a redundant compatibility shim.

USER appuser

FROM curl-fixed-system AS base

# AI 전용 Python 의존성 (단일 RUN으로 레이어 최소화). requirements 변경 시에만 재설치.
COPY requirements/constraints.txt requirements/common.txt requirements/worker-ai-common.txt requirements/worker-ai-cpu.txt requirements/worker-ai-excel.txt requirements/worker-ai-tools.txt ./requirements/
RUN pip install --user --no-cache-dir \
    -r requirements/worker-ai-cpu.txt \
    -r requirements/worker-ai-excel.txt \
    -r requirements/worker-ai-tools.txt \
    && python /usr/local/bin/verify-libpq.py

# Frame extraction uses the OpenCV wheel's embedded FFmpeg support. Fail the image
# build if a future wheel loses that capability; no system FFmpeg package is needed.
RUN python -c "import cv2; lines=[line.strip() for line in cv2.getBuildInformation().splitlines()]; assert any(line.startswith('FFMPEG:') and 'YES' in line.split() for line in lines), 'OpenCV wheel lacks FFmpeg video support'; print('OpenCV wheel video support OK')"

# CLIP-ViT-B-32 + paraphrase-multilingual-MiniLM-L12-v2 가중치 사전 캐시.
# 사고(2026-04-29 1차): 워커 부팅 후 첫 잡 처리 시 huggingface에서 600MB 다운로드 →
# 진행률 85%에서 5~15분 stuck. 인스턴스 5대 동시 다운로드로 더 심함.
# 이미지 빌드 시 한 번 받아두면 부팅 즉시 polling 가능, 매 retry/배포마다 즉시 효과.
# 코드 변경(academy/apps)으로 invalidate되지 않도록 COPY 위에 배치 (2026-04-29 2차).
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2'); SentenceTransformer('clip-ViT-B-32'); print('CLIP+MiniLM cached OK')" \
    || (echo "ERROR: model pre-cache failed" && exit 1)

# YOLO 문항 분리 모델 (V11_combined, 2026-05-06 학습, AWS Batch g4dn.xlarge T4) — 52.1MB.
# YOLOv8m + imgsz=1280 격상 (V9 v8s+1024 → param 2.3배, imgsz +25%) + augmentation 보강
# (mosaic 0.7 / degrees 3.0 / scale 0.4 / mixup 0.1) + V10 정제 풀 3,187 bbox (IOU outlier 20개 제거).
# 학습: 84 epoch (EarlyStop epoch 54), 3.4시간, T4 GPU.
# best mAP50=0.9711 / mAP50-95=**0.8750** (val 278 page, 619 instances).
# V9 비교: mAP50 0.9646 → 0.9711 (+0.7%) / mAP50-95 0.8655 → **0.8750 (+1.1%)** ⭐
# 정밀도 본질 향상 — bbox 위치 정확도 강화. 사용자 의도 "내 cut으로 AI가 학습" 부합.
# 학습 풀: 사용자 cut 3,187 bbox (T1 학원장 8 doc + T2 직접 cut 38 doc).
# 양식 분포: commercial 1,395 / academy 1,581 / student 170 / other 41.
# 추론 시간: V9 v8s+1024 대비 1.5-2배 (CPU). AI worker 5대 분산으로 운영 영향 작음.
# 보존 모델: yolo_v9_combined.pt (V9, 0.965/0.867) / yolo_v8s_groundtruth.pt (V8s, 0.979/0.836).
# AIConfig.YOLO_QUESTION_MODEL_PATH ENV로 활성화 — 회귀 시 V9 환경변수 1줄 복귀 가능.
COPY --chown=appuser:appuser models ./models
ENV YOLO_QUESTION_MODEL_PATH=/app/models/yolo_v11_combined.pt

# 앱 코드 (Base에 두지 않음) — 자주 변경되는 레이어를 가장 아래로
USER root
COPY --chown=appuser:appuser academy ./academy
COPY --chown=appuser:appuser apps ./apps
COPY --chown=appuser:appuser libs ./libs
COPY --chown=appuser:appuser manage.py ./
# AI Worker만 scripts 필요 (gate10 등)
COPY --chown=appuser:appuser scripts ./scripts

USER appuser

# HF Hub offline — runtime 에 cache 된 model 만 사용 (HEAD 검증 skip).
# 사고(2026-05-14 doc 773): image 에 CLIP pre-cache 됐는데 runtime 이 sentence-transformers/clip-ViT-B-32
# subdirectory config 들을 HF Hub 에 HEAD polling. rate limit (HF_TOKEN 없음) + network 지연으로
# 1 시간+ stall → SQS visibility timeout → message retry loop. 이 ENV 가 HEAD 검증 자체를 차단 →
# 즉시 cache hit → CLIP/MiniLM 모델 로드 수 초 이내.
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1

# Excel 파싱 워커 의존: academy.adapters.storage.r2_adapter
RUN python -c "from academy.adapters.storage.r2_adapter import R2ObjectStorageAdapter" || (echo "ERROR: R2ObjectStorageAdapter not importable" && exit 1)
# AI 파이프라인 의존: academy.adapters.ai.storage.downloader
RUN python -c "from academy.adapters.ai.storage.downloader import download_to_tmp" || (echo "ERROR: download_to_tmp not importable" && exit 1)
RUN python -c "import apps.worker.ai_worker.sqs_main_cpu; from academy.framework.workers.ai_sqs_worker import run_ai_sqs_worker; print('AI entrypoint import OK')"
# Render a Korean appendix as the runtime user before publishing this image.
RUN python -m scripts.verify_problem_studio_pdf
# OMR callbacks grade after the worker entrypoint configures Django; this import
# must succeed with worker settings and without API-only DRF dependencies.
RUN DJANGO_SETTINGS_MODULE=apps.api.config.settings.worker \
    SECRET_KEY=build-import-check \
    DB_NAME=build DB_USER=build DB_PASSWORD=build DB_HOST=localhost DB_PORT=5432 \
    python -c "import django; django.setup(); from apps.domains.results.services.grading_service import grade_submission; from apps.domains.submissions.services.ai_omr_result_mapper import apply_ai_result; from apps.domains.tools.problem_studio.explanation_workflow import handle_problem_studio_explanation_step; print('AI OMR and Problem Studio imports OK')"

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD kill -0 1 2>/dev/null || exit 1

# Verify the installed CLI/SONAME and trusted English/Korean data after Python dependencies.
RUN python /usr/local/bin/verify-tesseract.py

CMD ["python", "-m", "apps.worker.ai_worker.sqs_main_cpu"]
