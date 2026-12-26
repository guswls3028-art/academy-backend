# ==============================================================================
# API 서버 Dockerfile
# ==============================================================================
# Base = 런타임·공통 의존성만. 앱 코드는 여기서만 복사 (헥사고날·레이어 분리).
# ==============================================================================

ARG BASE_IMAGE=academy-base:latest
FROM ${BASE_IMAGE} AS curl-fixed-system
ARG LIBCURL_VERSION=8.23.0-2~bpo13+1
ARG LIBNGHTTP3_VERSION=1.15.0-1~bpo13+1
ARG LIBNGTCP2_VERSION=1.22.1-1~bpo13+1
ARG LIBBROTLI_VERSION=1.1.0-2+deb13u1

# 시스템·Python 의존성을 앱 소스보다 먼저 확정한다. 앱 코드 변경이
# apt/pip 레이어를 무효화하지 않아야 일반 릴리스가 캐시를 재사용한다.
USER root
# Problem Studio transfer packages use bounded local OCR for scanned pages.
# upload_complete source probing is fail-open; authoritative validation/transcoding
# remains isolated in the AWS Batch Video worker, so the API does not ship FFmpeg.
# perl-base is a same-layer package-configuration prerequisite only; the clean
# common base does not retain it and neither may this final runtime.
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
USER appuser

FROM curl-fixed-system AS base

# Shared requirements와 API-only deps를 한 번에 해석한다. api.txt는
# common.txt를, 두 파일은 constraints.txt를 참조하므로 모두 먼저 복사한다.
COPY --chown=appuser:appuser requirements/constraints.txt requirements/requirements.txt requirements/api.txt requirements/common.txt ./requirements/
RUN pip install --user --no-cache-dir \
    -r requirements/requirements.txt \
    -r requirements/api.txt \
    && python /usr/local/bin/verify-libpq.py

# Note: Phase 2 cross-encoder ML deps (torch + sentence-transformers + 모델)는
# 직접 평가에서 한국어 시험 문제에 부적합 확인 → 컨테이너에서 제거.
# 코드(apps/domains/matchup/reranker.py) + requirements/api-extras.txt는 보존.
# 향후 활성화 시 아래 두 줄 복원 + EBS 확장(8GB→20GB) 권장:
#   COPY requirements/api-extras.txt ./requirements/
#   RUN pip install --user --no-cache-dir -r requirements/api-extras.txt
#   RUN python -c "from sentence_transformers import CrossEncoder; CrossEncoder('<모델명>', max_length=512)"

# 앱 코드는 가장 자주 바뀌는 마지막 캐시 경계다. --chown으로 별도
# metadata-only chown 레이어가 전체 소스를 다시 기록하지 않게 한다.
COPY --chown=appuser:appuser academy ./academy
COPY --chown=appuser:appuser apps ./apps
COPY --chown=appuser:appuser libs ./libs
COPY --chown=appuser:appuser manage.py ./
COPY --chown=appuser:appuser scripts ./scripts

# 헬스체크: 컨테이너/ALB 생존성은 DB readiness와 분리한다.
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import requests; requests.get('http://localhost:8000/healthz', timeout=5)" || exit 1

# 포트 노출
EXPOSE 8000

# Gevent worker로 실행 (50명 원장 확장 대비)
# Migration은 CI/CD run-migrations job에서 실행됨 — 컨테이너 시작 시간 최소화
# 환경 변수로 오버라이드 가능:
# - GUNICORN_WORKERS: 워커 수 (기본값: 4)
# - GUNICORN_WORKER_CONNECTIONS: 연결 수 (기본값: 1000)
# ALB idle timeout 60초보다 길게 연결을 유지해 upstream 재사용 중 502를 방지한다.
# Verify the installed CLI/SONAME and trusted English/Korean data after Python dependencies.
RUN python /usr/local/bin/verify-tesseract.py

CMD ["sh", "-c", \
    "exec gunicorn \
    --bind 0.0.0.0:8000 \
    --workers ${GUNICORN_WORKERS:-4} \
    --worker-class gevent \
    --worker-connections ${GUNICORN_WORKER_CONNECTIONS:-1000} \
    --keep-alive 75 \
    --timeout 120 \
    --no-control-socket \
    --access-logfile - \
    --error-logfile - \
    apps.api.config.wsgi:application"]
