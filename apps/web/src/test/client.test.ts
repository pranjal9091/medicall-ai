import { describe, it, expect, vi, afterEach } from 'vitest';
import { ApiClientError, parseJsonResponse, api } from '../api/client';
import { isNgrokUrl } from '../lib/env';

describe('parseJsonResponse', () => {
  it('throws a clear ApiClientError when HTML is returned instead of JSON', async () => {
    const htmlResp = new Response('<!DOCTYPE html><html><body>SPA</body></html>', {
      status: 200,
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
    });

    await expect(parseJsonResponse(htmlResp, 'Calls API')).rejects.toThrow(ApiClientError);
    await expect(
      parseJsonResponse(
        new Response('<!DOCTYPE html><html></html>', { status: 200 }),
        'Calls API'
      )
    ).rejects.toThrow(/returned HTML \(HTTP 200\) instead of JSON/i);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('throws a clear ApiClientError on ngrok interstitial text/plain responses', async () => {
    const ngrokResp = new Response('You are about to visit example.ngrok-free.dev', {
      status: 200,
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });

    await expect(parseJsonResponse(ngrokResp, 'Overview metrics')).rejects.toThrow(
      /returned HTML \(HTTP 200\) instead of JSON/i
    );
  });

  it('identifies ngrok origins accurately', () => {
    expect(isNgrokUrl('https://demo.ngrok-free.dev/health')).toBe(true);
    expect(isNgrokUrl('https://demo.ngrok-free.app/api/v1/health')).toBe(true);
    expect(isNgrokUrl('https://medicall-api.onrender.com/health')).toBe(false);
    expect(isNgrokUrl('/api/v1/health')).toBe(false);
  });

  it('attaches ngrok-skip-browser-warning header only for ngrok URLs', async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify({ status: 'ok', service: 'medicall-api' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    await api.getApiHealth();
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    expect(headers['ngrok-skip-browser-warning']).toBeUndefined();

    vi.resetModules();
    vi.stubEnv('VITE_API_BASE_URL', 'https://demo.ngrok-free.dev');
    const ngrokClient = await import('../api/client');
    await ngrokClient.api.getApiHealth();
    const [ngrokUrl, ngrokInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(ngrokUrl).toBe('https://demo.ngrok-free.dev/api/v1/health');
    expect((ngrokInit.headers as Record<string, string>)['ngrok-skip-browser-warning']).toBe('1');
    vi.unstubAllEnvs();
  });

  it('extracts structured backend error messages on 4xx/5xx JSON responses', async () => {
    const errResp = new Response(
      JSON.stringify({
        error: {
          code: 'CONFIGURATION_ERROR',
          message: 'Missing live provider keys',
          missing_config: ['ELEVENLABS_API_KEY'],
        },
      }),
      { status: 503, headers: { 'Content-Type': 'application/json' } }
    );

    try {
      await parseJsonResponse(errResp, 'Voice worker WebRTC signaling');
      expect.unreachable('Expected ApiClientError');
    } catch (err) {
      expect(err).toBeInstanceOf(ApiClientError);
      const apiErr = err as ApiClientError;
      expect(apiErr.status).toBe(503);
      expect(apiErr.code).toBe('CONFIGURATION_ERROR');
      expect(apiErr.missingConfig).toEqual(['ELEVENLABS_API_KEY']);
      expect(apiErr.message).toBe('Missing live provider keys');
    }
  });
});
