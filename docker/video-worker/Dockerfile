# ==============================================================================
# Video Worker Dockerfile
# ==============================================================================
# Base = 런타임·공통 의존성만. 앱 코드는 여기서 복사.
# ==============================================================================

ARG BASE_IMAGE=academy-base:latest
# The speech model and executable are built once, never fetched by a Batch job.
FROM ${BASE_IMAGE} AS captions-builder
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates cmake curl espeak-ng git
RUN set -eux; \
    rev=96ec4d9823e9d0211944172da35f9f29134af990; \
    git init /tmp/whisper; \
    git -C /tmp/whisper fetch --depth 1 https://github.com/ggml-org/whisper.cpp.git "$rev"; \
    git -C /tmp/whisper checkout --detach FETCH_HEAD; \
    test "$(git -C /tmp/whisper rev-parse HEAD)" = "$rev"; \
    cmake -S /tmp/whisper -B /tmp/build -DCMAKE_BUILD_TYPE=Release \
      -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DGGML_CCACHE=OFF \
      -DWHISPER_BUILD_SERVER=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON; \
    cmake --build /tmp/build --target whisper-cli --parallel 3; \
    mkdir /opt/academy-captions; \
    install -m 0755 /tmp/build/bin/whisper-cli /opt/academy-captions/; \
    cp /tmp/whisper/LICENSE /opt/academy-captions/LICENSE.whisper-cpp; \
    espeak-ng -v en-us -s 145 -w /opt/academy-captions/example.wav "Please open your book. Today we will study mathematics."; \
    espeak-ng -v ko -s 145 -w /opt/academy-captions/example-ko.wav "안녕하세요. 오늘은 수학 공부를 하겠습니다. 책을 펴 주세요."
RUN set -eux; cd /opt/academy-captions; \
    curl --fail --location --proto '=https' --proto-redir '=https' --retry 4 -o LICENSE.whisper \
      https://raw.githubusercontent.com/openai/whisper/86098128c0b4f24f0e2aa2994de830614b474227/LICENSE; \
    echo 'b5d65a59060e68c4ff940e1eddfa6f94b2d68fdf58ed7f4dd57721c997e35e9d  LICENSE.whisper' | sha256sum -c -; \
    curl --fail --location --proto '=https' --proto-redir '=https' --retry 4 --max-time 240 -o base.bin \
      https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.bin; \
    echo '60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe  base.bin' | sha256sum -c -

FROM ${BASE_IMAGE} AS ffmpeg-builder

ARG FFMPEG_COMMIT=db05df9d135fb56a4babb836d5e9f5c1d984e087
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    git \
    libx264-dev \
    nasm \
    pkg-config \
    yasm \
    && rm -rf /var/lib/apt/lists/*
RUN git init /tmp/ffmpeg \
    && git -C /tmp/ffmpeg remote add origin https://github.com/FFmpeg/FFmpeg.git \
    && git -C /tmp/ffmpeg fetch --depth 1 origin "${FFMPEG_COMMIT}" \
    && git -C /tmp/ffmpeg checkout --detach FETCH_HEAD \
    && test "$(git -C /tmp/ffmpeg rev-parse HEAD)" = "${FFMPEG_COMMIT}"
RUN cd /tmp/ffmpeg \
    && ./configure \
        --prefix=/opt/academy-ffmpeg \
        --disable-autodetect \
        --disable-debug \
        --disable-doc \
        --disable-static \
        --enable-gpl \
        --enable-libx264 \
        --enable-pthreads \
        --enable-shared \
    && make -j"$(nproc)" \
    && make install \
    && printf '%s\n' "${FFMPEG_COMMIT}" > /opt/academy-ffmpeg/academy-source-commit

FROM ${BASE_IMAGE} AS base

ARG FFMPEG_COMMIT=db05df9d135fb56a4babb836d5e9f5c1d984e087
LABEL academy.ffmpeg.commit="${FFMPEG_COMMIT}"
ENV PATH="/opt/academy-ffmpeg/bin:${PATH}" \
    LD_LIBRARY_PATH="/opt/academy-ffmpeg/lib"

USER root
# Video Worker 전용 시스템 의존성. Debian ffmpeg/libav 패키지는 설치하지
# 않는다. 위의 고정 upstream commit은 CVE-2026-70628/70632 수정 두 개를
# 모두 포함하며, ECR의 패키지 버전 휴리스틱과 실제 런타임을 일치시킨다.
# perl-base is present only while Debian configures this same apt transaction.
RUN apt-get update && apt-get install -y --no-install-recommends \
    perl-base \
    libgl1 \
    libx264-164 \
    && dpkg --configure -a \
    && dpkg --purge --force-remove-essential perl-base \
    && apt-get autoremove -y --purge \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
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
COPY --from=ffmpeg-builder /opt/academy-ffmpeg /opt/academy-ffmpeg
RUN set -eux; \
    test "$(cat /opt/academy-ffmpeg/academy-source-commit)" = "${FFMPEG_COMMIT}"; \
    ffmpeg -hide_banner -version >/dev/null; \
    ffmpeg -hide_banner -encoders | grep -q "libx264"; \
    mkdir -p /tmp/ffmpeg-smoke; \
    ffmpeg -hide_banner -loglevel error \
      -f lavfi -i testsrc2=size=320x180:rate=15 \
      -f lavfi -i sine=frequency=1000:sample_rate=48000 \
      -t 2 -c:v libx264 -pix_fmt yuv420p -c:a aac \
      -f hls -hls_time 1 -hls_list_size 0 /tmp/ffmpeg-smoke/stream.m3u8; \
    ffprobe -v error -show_entries format=duration \
      -of default=noprint_wrappers=1:nokey=1 /tmp/ffmpeg-smoke/stream.m3u8; \
    rm -rf /tmp/ffmpeg-smoke

# /tmp transcode dirs (ECS_AL2023 default user may not be root)
RUN mkdir -p /tmp/video-worker /tmp/video-worker-locks && chown -R appuser:appuser /tmp/video-worker /tmp/video-worker-locks

USER appuser
# Shared requirements (API + Worker same file)
COPY --chown=appuser:appuser requirements/constraints.txt requirements/requirements.txt ./requirements/
RUN pip install --user --no-cache-dir -r requirements/requirements.txt \
    && python /usr/local/bin/verify-libpq.py

COPY --from=captions-builder /opt/academy-captions /opt/academy-captions
# 자주 바뀌는 앱 소스는 apt/pip 뒤에 둬 의존성 캐시를 보존한다.
COPY --chown=appuser:appuser academy ./academy
COPY --chown=appuser:appuser apps ./apps
COPY --chown=appuser:appuser libs ./libs
COPY --chown=appuser:appuser manage.py ./
# Exercise the packaged lecture encoder without starting the Batch entrypoint.
RUN --network=none --mount=type=bind,source=docker/video-worker/lecture-transcoder-smoke.py,target=/tmp/lecture-transcoder-smoke.py \
    PYTHONPATH="$PWD" python -B /tmp/lecture-transcoder-smoke.py
RUN --network=none PYTHONPATH="$PWD" python -B -m academy.adapters.video.lesson_speech
# Batch must remain the only video entry boundary; validate the SSM bootstrap
# module without starting a job or touching production resources.
RUN python -c "from apps.worker.video_worker.batch_entrypoint import REQUIRED_KEYS, load_env_from_ssm_json; assert 'DJANGO_SETTINGS_MODULE' in REQUIRED_KEYS; print('video Batch entrypoint import OK')"
# 헬스체크
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD kill -0 1 2>/dev/null || exit 1

# Video Worker 실행
# ENTRYPOINT: SSM /academy/workers/env fetch 후 batch_main exec.
# AWS Batch는 jobdef containerProperties.command로 항상 ["python","-m","...batch_main","Ref::job_id"]를 명시 → CMD는 fallback일 뿐.
ENTRYPOINT ["python", "-m", "apps.worker.video_worker.batch_entrypoint"]
CMD ["python", "-m", "apps.worker.video_worker.batch_main"]
