import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { LiveVoicePage } from '../pages/LiveVoicePage';
import { renderWithProviders } from './test-utils';
import { api, ApiClientError } from '../api/client';
import { RealtimeEventsProvider } from '../hooks/useRealtimeEvents';

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>();
  return {
    ...actual,
    api: {
      getWorkerHealth: vi.fn(),
      getCallDetail: vi.fn(),
      postWebRtcOffer: vi.fn(),
      patchWebRtcIce: vi.fn(),
    },
  };
});

describe('LiveVoicePage Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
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

  it('retains Phone Gate verification and verified number even after 70+ WS events during a live call', async () => {
    vi.mocked(api.getWorkerHealth).mockResolvedValue({
      status: 'ok',
      service: 'medicall-voice-worker',
      version: '0.1.0',
      timestamp_utc: '2026-11-29T10:00:00Z',
      active_sessions: 0,
      max_concurrent_sessions: 16,
      webrtc_connection_mode: 'multiple',
      live_pipeline_configured: true,
      missing_config: [],
      llm_model: 'gemini-3.1-flash-lite',
      stt_model: 'scribe_v2_realtime',
      tts_model: 'eleven_flash_v2_5',
    });
    vi.mocked(api.postWebRtcOffer).mockResolvedValue({
      sdp: 'v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n',
      type: 'answer',
      pc_id: 'pc-long-call-1',
      call_id: 'call-long-1',
    });
    vi.mocked(api.getCallDetail).mockResolvedValue(null as never);

    let wsInstance: { onopen?: () => void; onmessage?: (ev: { data: string }) => void; close: () => void; send: () => void; readyState: number } | null = null;
    class MockWebSocket {
      static OPEN = 1;
      readyState = 1;
      onopen?: () => void;
      onmessage?: (ev: { data: string }) => void;
      onclose?: () => void;
      onerror?: () => void;
      constructor() {
        wsInstance = this;
        queueMicrotask(() => this.onopen?.());
      }
      send() {}
      close() {}
    }

    class MockPeerConnection {
      iceGatheringState = 'complete';
      connectionState = 'connected';
      localDescription = { sdp: 'v=0\r\n', type: 'offer' as RTCSdpType };
      onconnectionstatechange?: () => void;
      onicecandidate?: (e: unknown) => void;
      ondatachannel?: (e: unknown) => void;
      ontrack?: (e: unknown) => void;
      addEventListener() {}
      removeEventListener() {}
      createDataChannel() {
        return { readyState: 'open', send() {}, close() {} };
      }
      addTrack() {}
      async createOffer() {
        return { sdp: 'v=0\r\n', type: 'offer' as RTCSdpType };
      }
      async setLocalDescription() {}
      async setRemoteDescription() {
        this.onconnectionstatechange?.();
      }
      close() {}
    }

    vi.stubGlobal('WebSocket', MockWebSocket);
    vi.stubGlobal('RTCPeerConnection', MockPeerConnection);
    vi.stubGlobal(
      'RTCSessionDescription',
      class {
        constructor(init: RTCSessionDescriptionInit) {
          Object.assign(this, init);
        }
      }
    );
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: {
        getUserMedia: vi.fn().mockResolvedValue({
          getAudioTracks: () => [{ enabled: true, stop: vi.fn() }],
          getTracks: () => [{ stop: vi.fn() }],
        }),
      },
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <RealtimeEventsProvider>
          <MemoryRouter>
            <LiveVoicePage />
          </MemoryRouter>
        </RealtimeEventsProvider>
      </QueryClientProvider>
    );

    const startBtn = screen.getByRole('button', { name: /start voice call/i });
    await act(async () => {
      fireEvent.click(startBtn);
    });

    await waitFor(() => {
      expect(screen.getByText('pc-long-call-1')).toBeInTheDocument();
    });

    await act(async () => {
      wsInstance?.onmessage?.({
        data: JSON.stringify({
          event_id: 'evt-start',
          event_type: 'CALL_STARTED',
          timestamp: '2026-11-29T10:00:00Z',
          call_id: 'call-long-1',
          data: { pc_id: 'pc-long-call-1' },
        }),
      });
      for (let i = 0; i < 70; i += 1) {
        wsInstance?.onmessage?.({
          data: JSON.stringify({
            event_id: `evt-hb-${i}`,
            event_type: i % 2 === 0 ? 'HEARTBEAT' : 'AGENT_STATE_CHANGED',
            timestamp: '2026-11-29T10:00:01Z',
            call_id: i % 2 === 0 ? null : 'call-long-1',
            data: i % 2 === 0 ? { status: 'alive' } : { current_state: 'SPEAKING' },
          }),
        });
      }
      wsInstance?.onmessage?.({
        data: JSON.stringify({
          event_id: 'evt-pv-verified',
          event_type: 'PHONE_VERIFICATION_UPDATED',
          timestamp: '2026-11-29T10:01:00Z',
          call_id: 'call-long-1',
          data: {
            verification_status: 'VERIFIED',
            phone_confirmed: true,
            caller_phone_masked: '+91 ••••••7094',
          },
        }),
      });
    });

    expect(screen.getByText('verified')).toBeInTheDocument();
    expect(screen.getByText('+91 ••••••7094')).toBeInTheDocument();
  });
});
