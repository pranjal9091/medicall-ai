import { describe, it, expect } from 'vitest';
import { ApiClientError, parseJsonResponse } from '../api/client';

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
