function normalizeBaseUrl(raw: string | undefined): string {
  return (raw ?? '').trim().replace(/\/+$/, '');
}

export function getApiBaseUrl(): string {
  return normalizeBaseUrl(import.meta.env.VITE_API_BASE_URL);
}

export function getVoiceWorkerBaseUrl(): string {
  return normalizeBaseUrl(import.meta.env.VITE_VOICE_WORKER_URL);
}

export function getEventsWsUrl(): string {
  const explicitWs = normalizeBaseUrl(import.meta.env.VITE_WS_BASE_URL);
  if (explicitWs) {
    return `${explicitWs}/ws/v1/events`;
  }
  const apiBase = getApiBaseUrl();
  if (apiBase) {
    const wsOrigin = apiBase.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:');
    return `${wsOrigin}/ws/v1/events`;
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/ws/v1/events`;
}

export function isLocalBrowserHost(): boolean {
  if (typeof window === 'undefined') return true;
  const host = window.location.hostname;
  return host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
}

export function isNgrokUrl(url: string): boolean {
  try {
    const base = typeof window !== 'undefined' ? window.location.origin : 'http://localhost';
    const parsed = new URL(url, base);
    const host = parsed.hostname.toLowerCase();
    return host.endsWith('.ngrok-free.dev') || host.endsWith('.ngrok-free.app') || host.includes('.ngrok.');
  } catch {
    return false;
  }
}

export function getBackendRoutingHint(): string {
  if (isLocalBrowserHost()) {
    return 'Ensure the local FastAPI API and voice worker processes are running cleanly.';
  }
  const apiBase = getApiBaseUrl();
  const voiceBase = getVoiceWorkerBaseUrl();
  if (!apiBase || !voiceBase) {
    return (
      'Set VITE_API_BASE_URL, VITE_WS_BASE_URL, and VITE_VOICE_WORKER_URL in Vercel ' +
      'environment variables and redeploy to connect this frontend to your hosted backend.'
    );
  }
  return 'Check that the hosted backend services are running and CORS_ORIGINS includes this site origin.';
}
