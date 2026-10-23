# syntax=docker/dockerfile:1
FROM python:3.14-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install uv for fast dependency resolution
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ENV PATH="/bin:$PATH"

# Copy dependency manifests first for layer caching
COPY pyproject.toml uv.lock ./

# Install dependencies into the system environment
RUN uv sync --frozen --no-dev --no-install-project

# Copy application code
COPY app ./app
COPY main.py alembic.ini ./
COPY alembic ./alembic

ENV PATH="/app/.venv/bin:$PATH"

# Release id reported to web clients (X-App-Version, GET /api/v1/version).
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION

# Run migrations and start the API by default
CMD ["sh", "-c", "python -m alembic upgrade heads && python -m uvicorn main:app --host 0.0.0.0 --port 8000"]
