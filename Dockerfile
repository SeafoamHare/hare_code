# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.7.8 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable


FROM python:3.12-slim-bookworm AS runtime

# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash git tini \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 hare \
    && useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /bin/bash hare \
    && install -d -o 10001 -g 10001 /data /data/sessions /data/tasks /data/memory /workspace

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:${PATH}" \
    HOME="/data" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HARE_HOST="0.0.0.0" \
    HARE_PORT="7437" \
    HARE_LOG_DIR="" \
    HARE_LOG_FORMAT="json" \
    HARE_SESSION_DIR="/data/sessions" \
    HARE_TASK_DIR="/data/tasks" \
    HARE_MEMORY_DIR="/data/memory"

USER 10001:10001

EXPOSE 7437

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["hare", "ping", "--host", "127.0.0.1", "--timeout", "1"]

ENTRYPOINT ["tini", "--", "hare-core"]
