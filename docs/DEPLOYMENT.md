# MediCall AI — Production Deployment Guide

## Architecture Topology

MediCall AI splits cleanly into two deployment tiers:

1. **Frontend Dashboard & Voice Console (`apps/web`):**
   - Deployed as a static Vite + React SPA on **Vercel**: `https://medicall-ai.vercel.app`
   - Configured via [`apps/web/vercel.json`](../apps/web/vercel.json) (`framework: "vite"`, `outputDirectory: "dist"`, SPA rewrites to `/index.html`) and [`apps/web/.vercelignore`](../apps/web/.vercelignore).
2. **Stateful Backend + Pipecat WebRTC Voice Worker (`services/api` + `services/voice-worker`):**
   - **Cannot** run on Vercel serverless functions because:
     - `services/api` maintains persistent SQLite WAL storage and long-lived `/ws/v1/events` WebSocket connections.
     - `services/voice-worker` maintains long-lived `aiortc` SmallWebRTC peer connections, Silero VAD / LocalSmartTurn v3 in-memory state, and streaming ElevenLabs/Gemini WebSockets.
   - Deployed via [`Dockerfile.backend`](../Dockerfile.backend), [`deploy/nginx-backend.conf`](../deploy/nginx-backend.conf), [`deploy/start-backend.sh`](../deploy/start-backend.sh), and [`render.yaml`](../render.yaml) on any container platform with persistent disk support (Render, Railway, Fly.io, or Docker VM).

---

## Step 1 — Deploy the Backend Container (Render Blueprint / Docker Host)

[`Dockerfile.backend`](../Dockerfile.backend) bundles `services/api` (`127.0.0.1:8000`), `services/voice-worker` (`127.0.0.1:8001`), Alembic migrations, deterministic seed (`AUTO_SEED_DB=true`), and Nginx (`$PORT`) into one unified HTTPS origin:
- `/api/*` and `/ws/*` → FastAPI backend (`127.0.0.1:8000`)
- `/health`, `/readiness`, `/webrtc/offer`, `/sessions` → Pipecat voice worker (`127.0.0.1:8001`)

### Render (Blueprint)
1. In the Render Dashboard, click **New → Blueprint** and select `pranjal9091/medicall-ai` (using [`render.yaml`](../render.yaml)).
2. Enter secret environment variables securely in the Render dashboard (never commit `.env`):
   - `ELEVENLABS_API_KEY` (rotated key)
   - `GEMINI_API_KEY` (rotated key)
   - Keep `CORS_ORIGINS=https://medicall-ai.vercel.app` (comma-separated if adding custom domains)
   - `INTERNAL_SERVICE_TOKEN` and `ADMIN_API_TOKEN` are auto-generated via `generateValue: true`.
3. Note on WebRTC NAT / Firewalls: PaaS HTTP proxies do not forward arbitrary inbound UDP. For calls across restrictive NAT/cellular networks in cloud production, set `WEBRTC_TURN_URL`, `WEBRTC_TURN_USERNAME`, and `WEBRTC_TURN_CREDENTIAL` in backend environment variables (or run Docker on a VM / Fly.io with UDP allowed).

### Local / Self-Hosted Docker Verification
```bash
docker build -f Dockerfile.backend -t medicall-backend:verify .
docker run -d --name medicall-backend -p 18080:8080 \
  -e APP_ENV=production \
  -e INTERNAL_SERVICE_TOKEN="<strong-32-char-secret>" \
  -e ADMIN_API_TOKEN="<strong-32-char-admin-secret>" \
  -e ELEVENLABS_API_KEY="<elevenlabs-key>" \
  -e ELEVENLABS_VOICE_ID="EXAVITQu4vr4xnSDxMaL" \
  -e GEMINI_API_KEY="<gemini-key>" \
  -e GEMINI_MODEL="gemini-3.1-flash-lite" \
  -e CORS_ORIGINS="https://medicall-ai.vercel.app" \
  -v medicall_data:/app/data \
  medicall-backend:verify
```

---

## Step 2 — Connect Vercel Frontend (`apps/web`) to the Hosted Backend

In the Vercel dashboard for project **`medicall-ai`** → **Settings → Environment Variables** (Production & Preview), add **non-secret public URLs only**:

```env
VITE_API_BASE_URL=https://<your-backend-host>
VITE_WS_BASE_URL=wss://<your-backend-host>
VITE_VOICE_WORKER_URL=https://<your-backend-host>
```

Never place `ELEVENLABS_API_KEY`, `GEMINI_API_KEY`, `INTERNAL_SERVICE_TOKEN`, or `ADMIN_API_TOKEN` in any `VITE_*` variable.

Then trigger a production redeploy so Vite bakes the public origin URLs into `dist/`:

```bash
cd apps/web
npx vercel deploy --prod --yes --project medicall-ai
```

---

## Step 3 — Post-Deployment Security Checklist

1. **Rotate previously shared API keys** (`ELEVENLABS_API_KEY`, `GEMINI_API_KEY`) immediately before final submission.
2. Verify `/docs`, `/redoc`, and `/openapi.json` return HTTP `404` when `APP_ENV=production`.
3. Verify `/api/v1/system/readiness` returns `{"status":"ready"}` and `/readiness` returns `{"status":"ready"}` without exposing secrets.
4. Confirm `CORS_ORIGINS` strictly lists `https://medicall-ai.vercel.app` (never `*` with credentials) and `/ws/v1/events` uses `wss://`.
5. Note documented dashboard scope: read routes (`GET /api/v1/appointments`, `/api/v1/calls`, `/api/v1/activity/tools`, `/ws/v1/events`) return masked caller data (`+91 ••••••7094`) and should sit behind an SSO/auth gateway for public clinic use.
