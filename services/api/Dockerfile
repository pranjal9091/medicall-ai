FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /bin/

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
COPY services/api/pyproject.toml services/api/pyproject.toml
COPY services/voice-worker/pyproject.toml services/voice-worker/pyproject.toml

RUN uv sync --frozen --package medicall-api --no-dev --no-install-workspace

COPY services/api ./services/api

RUN uv sync --frozen --package medicall-api --no-dev && mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD uv run --no-sync python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/system/readiness', timeout=3)"

CMD ["sh", "-c", "mkdir -p /app/data && uv run --no-sync alembic -c services/api/alembic.ini upgrade head && if [ \"${AUTO_SEED_DB:-true}\" = \"true\" ]; then uv run --no-sync python -m medicall_api.db.seed; fi && exec uv run --no-sync uvicorn medicall_api.main:app --host 0.0.0.0 --port 8000"]
