import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { LiveVoicePage } from '../pages/LiveVoicePage';
import { renderWithProviders } from './test-utils';
import { api, ApiClientError } from '../api/client';

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>();
  return {
    ...actual,
    api: {
      getWorkerHealth: vi.fn(),
      postWebRtcOffer: vi.fn(),
      patchWebRtcIce: vi.fn(),
    },
  };
});

describe('LiveVoicePage Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders session controls and worker diagnostics accurately', async () => {
    vi.mocked(api.getWorkerHealth).mockResolvedValue({
      status: 'ok',
      service: 'medicall-voice-worker',
      version: '0.1.0',
      timestamp_utc: '2026-11-27T10:00:00Z',
      active_sessions: 0,
      max_concurrent_sessions: 10,
      webrtc_connection_mode: 'loopback_test_sandbox',
      live_pipeline_configured: false,
      missing_config: ['ELEVENLABS_API_KEY', 'GEMINI_API_KEY'],
      llm_model: 'gemini-3.6-flash',
      stt_model: 'scribe_v2_realtime',
      tts_model: 'eleven_flash_v2_5',
    });

    renderWithProviders(<LiveVoicePage />);

    // Assert header
    expect(screen.getByText('Live Voice Reception Assistant')).toBeInTheDocument();

    // Assert status displays sandbox mode and dynamic model labels from /health
    await waitFor(() => {
      expect(screen.getByText(/Provider Sandbox/i)).toBeInTheDocument();
      expect(screen.getByText(/Gemini 3\.6 Flash/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/ElevenLabs Scribe v2 Realtime/i)).toBeInTheDocument();
    expect(screen.getByText(/ElevenLabs Flash v2\.5/i)).toBeInTheDocument();

    // Start call button should be present
    expect(screen.getByRole('button', { name: /start voice call/i })).toBeInTheDocument();

    // Ensure no fabricated assistant greeting is rendered before real RTVI events arrive
    expect(screen.queryByText(/connected and listening/i)).not.toBeInTheDocument();
  });

  it('dynamically updates displayed LLM label when worker reports another Gemini model', async () => {
    vi.mocked(api.getWorkerHealth).mockResolvedValue({
      status: 'ok',
      service: 'medicall-voice-worker',
      version: '0.1.0',
      timestamp_utc: '2026-11-27T10:00:00Z',
      active_sessions: 0,
      max_concurrent_sessions: 10,
      webrtc_connection_mode: 'multiple',
      live_pipeline_configured: true,
      missing_config: [],
      llm_model: 'gemini-3.1-flash-lite',
      stt_model: 'scribe_v2_realtime',
      tts_model: 'eleven_flash_v2_5',
    });

    renderWithProviders(<LiveVoicePage />);

    await waitFor(() => {
      expect(screen.getByText(/Gemini 3\.1 Flash Lite/i)).toBeInTheDocument();
    });
  });

  it('shows Voice Worker Unavailable instead of Missing Live API Keys when /health fails or returns HTML', async () => {
    vi.mocked(api.getWorkerHealth).mockRejectedValue(
      new ApiClientError(
        'Voice worker health returned HTML (HTTP 200) instead of JSON. Set VITE_VOICE_WORKER_URL.',
        { status: 200, code: 'HTML_INSTEAD_OF_JSON', isHtmlResponse: true }
      )
    );

    renderWithProviders(<LiveVoicePage />);

    await waitFor(
      () => {
        expect(screen.getByText(/Voice Worker Unavailable/i)).toBeInTheDocument();
      },
      { timeout: 3000 }
    );
    expect(screen.queryByText(/Provider Sandbox: Missing Live API Keys/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Voice Worker Connection Issue/i)).toBeInTheDocument();
  });
});
