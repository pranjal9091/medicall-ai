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
