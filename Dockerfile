# syntax=docker/dockerfile:1.7

ARG PYTHON_IMAGE=python:3.14-slim-bookworm

# ---------------------------------------------------------------- dependencies
FROM ${PYTHON_IMAGE} AS deps
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

FROM deps AS dev-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project

# ---------------------------------------------------------------- tests / dev
FROM ${PYTHON_IMAGE} AS dev
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=dev-deps /opt/venv /opt/venv
COPY . .
CMD ["pytest", "-q"]

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LESSON_IMAGE_STORAGE_PATH=/data/lesson-images \
    LESSON_VIDEO_STORAGE_PATH=/data/lesson-videos \
    AI_ATTACHMENT_STORAGE_PATH=/data/ai-attachments \
    LESSON_DOCUMENT_STORAGE_PATH=/data/lesson-documents \
    KB_FILE_STORAGE_PATH=/data/kb-files
RUN groupadd --system app && useradd --system --gid app --home /app app \
    && mkdir -p /data/lesson-images /data/ai-attachments /data/lesson-documents /data/kb-files && chown -R app:app /data
WORKDIR /app
COPY --from=deps /opt/venv /opt/venv
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app config ./config
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app app ./app
# Release id reported to web clients (X-App-Version, GET /api/v1/version).
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=2).status == 200 else 1)"
# Migrations run before the API starts (as the previous dev image did); workers: python -m app.workers
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*'"]

# Both ML images use the isolated Python version supported by the model dependencies.
FROM ${PYTHON_IMAGE} AS transcription-base
COPY --from=ghcr.io/astral-sh/uv:0.10.10 /uv /bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/ml-python \
    UV_PROJECT_ENVIRONMENT=/opt/transcription-venv \
    UV_LINK_MODE=copy
WORKDIR /transcription-ml
COPY transcription-ml/pyproject.toml transcription-ml/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv python install 3.13.12

FROM transcription-base AS transcription-fast-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --python 3.13.12 --only-group fast

FROM transcription-base AS transcription-deps
ARG TRANSCRIPTION_ACCELERATOR=cpu
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --python 3.13.12 --extra "$TRANSCRIPTION_ACCELERATOR"

FROM runtime AS transcription-runtime
USER root
RUN mkdir -p /data/transcription-models /data/transcription-queue \
    && chown app:app /data/transcription-models /data/transcription-queue
COPY transcription-ml/worker.py /app/transcription-ml/worker.py
ENV TRANSCRIPTION_PYTHON=/opt/transcription-venv/bin/python \
    TRANSCRIPTION_MODEL_CACHE_DIR=/data/transcription-models

FROM transcription-runtime AS transcription-fast-api
COPY --from=transcription-fast-deps /opt/ml-python /opt/ml-python
COPY --from=transcription-fast-deps /opt/transcription-venv /opt/transcription-venv
USER app

FROM transcription-runtime AS transcription-api
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=transcription-deps /opt/ml-python /opt/ml-python
COPY --from=transcription-deps /opt/transcription-venv /opt/transcription-venv
USER app

FROM transcription-fast-api AS default
