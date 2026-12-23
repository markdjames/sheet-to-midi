# syntax=docker/dockerfile:1
#
# Sheet to MIDI, with Audiveris. linux/amd64 only: Audiveris is installed from its x86_64
# Ubuntu package. Build with:
#
#   docker build --platform linux/amd64 -t sheet-to-midi .
#
# See "Run with Docker" in the README.

ARG PYTHON=python3.12

# ---- the architecture check, run on the build machine itself, so that it fails with this
# message rather than "exec format error" where there is no emulation for the target. It
# needs BuildKit (Docker's default builder), which sets TARGETARCH ----
FROM --platform=$BUILDPLATFORM ubuntu:24.04 AS platform
ARG TARGETPLATFORM
ARG TARGETARCH
RUN if [ "$TARGETARCH" != "amd64" ]; then \
      echo "sheet-to-midi builds for linux/amd64 only (Audiveris ships an x86_64 package)," \
           "not ${TARGETPLATFORM:-an unknown platform (TARGETARCH is unset: build with BuildKit)}." \
           "Use: docker build --platform linux/amd64 ." >&2; \
      exit 1; \
    fi \
    && touch /amd64

# ---- build: Audiveris unpacked, and the app in a virtualenv ----
FROM ubuntu:24.04 AS build
ARG PYTHON
COPY --from=platform /amd64 /tmp/amd64

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl "$PYTHON" "$PYTHON-venv" \
    && rm -rf /var/lib/apt/lists/*

COPY scripts/install-audiveris.sh /tmp/install-audiveris.sh
RUN /tmp/install-audiveris.sh /opt/audiveris

# The English data for the Tesseract library inside Audiveris: without it Audiveris logs
# "No installed OCR languages" and reads no text (titles, lyrics, chord names, tempo words).
COPY scripts/install-ocr-data.sh /tmp/install-ocr-data.sh
RUN /tmp/install-ocr-data.sh /opt/tessdata

# uv, only in this stage: from PyPI rather than an image, so the build needs no registry
# beyond Docker Hub, and pinned by the hash of its manylinux x86_64 wheel.
ARG UV_VERSION=0.11.32
ARG UV_SHA256=3da76cd4e2697de30928b8a8524bd39183ac1e08cb7e72833807c022b7cba6c4
RUN "$PYTHON" -m venv /opt/uv \
    && echo "uv==$UV_VERSION --hash=sha256:$UV_SHA256" > /tmp/uv-requirements.txt \
    && /opt/uv/bin/pip install --no-cache-dir --only-binary :all: --require-hashes \
       -r /tmp/uv-requirements.txt

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/bin/$PYTHON
# Dependencies first, so a change to the app's code doesn't reinstall them.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN /opt/uv/bin/uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN /opt/uv/bin/uv sync --locked --no-dev --no-editable

# ---- runtime ----
FROM ubuntu:24.04
ARG PYTHON

# fontconfig and a font are not optional: without them Audiveris's bundled Java crashes in
# java.awt.Font and every job fails, although the image builds and starts. The X libraries
# the Audiveris package lists aren't needed: in batch mode its Java runs headless.
RUN apt-get update \
    && apt-get install -y --no-install-recommends "$PYTHON" fontconfig fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 --user-group app \
    && mkdir /data && chown app:app /data

COPY --from=build /opt/audiveris /opt/audiveris
COPY --from=build /opt/tessdata /opt/tessdata
COPY --from=build /app/.venv /app/.venv

# Audiveris takes TESSDATA_PREFIX as the folder holding the .traineddata files itself.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    AUDIVERIS_BIN=/opt/audiveris/opt/audiveris/bin/Audiveris \
    TESSDATA_PREFIX=/opt/tessdata \
    DATA_DIR=/data \
    PORT=8000

USER app
WORKDIR /home/app
VOLUME ["/data"]
EXPOSE 8000

# No curl here: Python asks, bypassing any proxy set on the container. Any answer but 200
# (503 says which check failed) is unhealthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as u; u.build_opener(u.ProxyHandler({})).open(f\"http://127.0.0.1:{os.environ.get('PORT', '8000')}/health\", timeout=4)"]

CMD ["sh", "-c", "exec uvicorn sheet_to_midi.app:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
