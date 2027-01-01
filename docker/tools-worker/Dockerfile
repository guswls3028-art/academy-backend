# ==============================================================================
# Tools Worker Dockerfile
# ==============================================================================
# Lightweight worker for deterministic document conversion, bounded OCR, and
# spreadsheet tasks. Keep this separate from AI worker model caches and ML deps.
# ==============================================================================

ARG BASE_IMAGE=academy-base:latest
FROM python:3.11-slim@sha256:90744cff8f32887f075c47d747a173ff333e9e98801667af93c357fa9f5e28ff AS cups-openssl-build
COPY docker/native-security/upgrade-apt.sh /usr/local/bin/upgrade-apt.sh
RUN sh /usr/local/bin/upgrade-apt.sh && apt-get install -y --no-install-recommends \
    autoconf build-essential ca-certificates curl dpkg-dev gettext \
    libavahi-client-dev libdbus-1-dev libkrb5-dev libpaper-dev libssl-dev \
    pkg-config quilt zlib1g-dev
COPY docker/native-security/build-cups-openssl.sh /usr/local/bin/
RUN sh /usr/local/bin/build-cups-openssl.sh /out

FROM ${BASE_IMAGE} AS curl-fixed-system
ARG LIBCURL_VERSION=8.23.0-2~bpo13+1
ARG LIBNGHTTP3_VERSION=1.15.0-1~bpo13+1
ARG LIBNGTCP2_VERSION=1.22.1-1~bpo13+1
ARG LIBBROTLI_VERSION=1.1.0-2+deb13u1

ENV WORKER_TYPE=TOOLS

USER root
COPY --from=cups-openssl-build /out/ /tmp/academy-cups/
COPY docker/native-security/verify-cups.py /usr/local/bin/
# Problem Studio 원본 이관은 스캔 PDF/이미지의 제한적 OCR까지 tools worker에서
# 끝내야 API 60초 경계를 피하면서도 산출물 품질이 API와 일치한다.
# perl-base exists only while Debian configures this same apt transaction.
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
    libseccomp2 \
    libx11-6 libx11-xcb1 libxinerama1 libsm6 libice6 \
    libfontconfig1 libfreetype6 libcairo2 libglib2.0-0t64 \
    libdbus-1-3 libnss3 /tmp/academy-cups/libcups2t64-openssl.deb \
    && dpkg --configure -a \
    && test "$(dpkg-query -W -f='${Version}' libbrotli1)" = "${LIBBROTLI_VERSION}" \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libglib2.0-0t64)" ge "2.84.4-3~deb13u4" \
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
    && python /usr/local/bin/verify-cups.py \
    && rm -rf /tmp/academy-cups \
    && python /usr/local/bin/verify-expat.py --library libexpat.so.1 --python --package \
    && python /usr/local/bin/verify-aligned-new.py \
    && python /usr/local/bin/verify-tiff.py

# Official, checksum-pinned MIT-licensed native HWP/HWPX renderer. No Python
# binding, browser service or external document upload is involved.
COPY --chown=appuser:appuser scripts/install-resource-reader.py /tmp/install-resource-reader.py
RUN python /tmp/install-resource-reader.py && rm /tmp/install-resource-reader.py
COPY --chown=appuser:appuser scripts/install-resource-office.py /tmp/install-resource-office.py
RUN python /tmp/install-resource-office.py && rm /tmp/install-resource-office.py \
    && test -z "$(dpkg --audit)" && apt-get check \
    && ! command -v perl >/dev/null 2>&1 \
    && python /usr/local/bin/verify-krb5.py --package \
    && python /usr/local/bin/verify-sqlite.py --package \
    && python /usr/local/bin/verify-sasl.py

USER appuser

FROM curl-fixed-system AS base

COPY --chown=appuser:appuser requirements/constraints.txt requirements/common.txt requirements/worker-tools.txt ./requirements/
RUN pip install --user --no-cache-dir -r requirements/worker-tools.txt \
    && python /usr/local/bin/verify-libpq.py
RUN python /usr/local/bin/verify-cups.py --office

# 앱 소스는 의존성 설치 뒤에 둬 일반 코드 변경 시 pip 캐시를 보존한다.
COPY --chown=appuser:appuser academy ./academy
COPY --chown=appuser:appuser apps ./apps
COPY --chown=appuser:appuser libs ./libs
COPY --chown=appuser:appuser manage.py ./

RUN python -c "from academy.application.use_cases.tools.worker_dispatcher import handle_tools_job; from academy.application.services.excel_parsing_service import ExcelParsingService; print(handle_tools_job.__name__, ExcelParsingService.__name__)"
RUN DJANGO_SETTINGS_MODULE=apps.api.config.settings.worker python -c "import django; django.setup(); from apps.domains.attendance.roster_membership import write_session_roster_membership; from apps.domains.fees.models import StudentFee; from apps.support.students.course_worker import run_course_import; print(write_session_roster_membership.__name__, StudentFee._meta.label, run_course_import.__name__)"
RUN python -c "from academy.adapters.ai.detection.segment_dispatcher import segment_questions_multipage; print(segment_questions_multipage.__name__)"
RUN python -c "import apps.worker.tools_worker.sqs_main; from academy.framework.workers.ai_sqs_worker import run_ai_sqs_worker; print('tools entrypoint import OK')"

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD kill -0 1 2>/dev/null || exit 1

# Verify the installed CLI/SONAME and trusted English/Korean data after Python dependencies.
RUN python /usr/local/bin/verify-tesseract.py

CMD ["python", "-m", "apps.worker.tools_worker.sqs_main"]
