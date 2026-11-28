#!/bin/sh
set -eu

export PORT="${PORT:-8080}"
export API_HOST="${API_HOST:-127.0.0.1}"
export API_PORT="${API_PORT:-8000}"
export VOICE_WORKER_HOST="${VOICE_WORKER_HOST:-127.0.0.1}"
export VOICE_WORKER_PORT="${VOICE_WORKER_PORT:-8001}"
export BACKEND_API_BASE_URL="${BACKEND_API_BASE_URL:-http://127.0.0.1:8000}"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:////app/data/medicall.db}"

mkdir -p /app/data

# Render nginx reverse proxy config with runtime $PORT
envsubst '$PORT' < /etc/nginx/templates/default.conf.template > /etc/nginx/conf.d/default.conf
rm -f /etc/nginx/sites-enabled/default

# Run database migrations and deterministic clinic seed (idempotent)
uv run --no-sync alembic -c services/api/alembic.ini upgrade head
if [ "${AUTO_SEED_DB:-true}" = "true" ]; then
  uv run --no-sync python -m medicall_api.db.seed
fi

API_PID=""
VOICE_PID=""
NGINX_PID=""

cleanup() {
  for pid in "$NGINX_PID" "$VOICE_PID" "$API_PID"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done
  wait || true
}
trap cleanup INT TERM EXIT

# 1. Start MediCall FastAPI backend
uv run --no-sync uvicorn medicall_api.main:app --host 127.0.0.1 --port 8000 &
API_PID=$!

# Wait for API readiness cleanly before starting voice-worker
i=0
until uv run --no-sync python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/system/readiness', timeout=2)" 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -ge 30 ]; then
    echo "API failed readiness wait" >&2
    exit 1
  fi
  sleep 1
done

# 2. Start Pipecat SmallWebRTC voice worker
uv run --no-sync uvicorn medicall_voice.main:app --host 127.0.0.1 --port 8001 &
VOICE_PID=$!

# Wait for voice worker /health before exposing nginx traffic
j=0
until uv run --no-sync python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=2)" 2>/dev/null; do
  j=$((j + 1))
  if [ "$j" -ge 30 ]; then
    echo "Voice worker failed health wait" >&2
    exit 1
  fi
  sleep 1
done

# 3. Start reverse proxy exposing /api, /ws, /health, /readiness, /webrtc/offer on $PORT
nginx -g 'daemon off;' &
NGINX_PID=$!

wait "$NGINX_PID"
