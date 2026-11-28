FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /bin/

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    libopus0 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
COPY services/api/pyproject.toml services/api/pyproject.toml
COPY services/voice-worker/pyproject.toml services/voice-worker/pyproject.toml

RUN uv sync --frozen --package medicall-voice --no-dev --no-install-workspace

COPY services/voice-worker ./services/voice-worker

RUN uv sync --frozen --package medicall-voice --no-dev

EXPOSE 8001

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD uv run --no-sync python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3)"

CMD ["uv", "run", "--no-sync", "uvicorn", "medicall_voice.main:app", "--host", "0.0.0.0", "--port", "8001"]
