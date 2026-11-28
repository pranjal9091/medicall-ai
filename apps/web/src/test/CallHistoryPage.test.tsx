import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { CallHistoryPage } from '../pages/CallHistoryPage';
import { renderWithProviders } from './test-utils';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getCalls: vi.fn(),
    getCallDetail: vi.fn(),
  },
}));

describe('CallHistoryPage Component', () => {
  const mockCalls = [
    {
      id: 'call-sess-1001',
      pc_id: 'pc-1',
      status: 'COMPLETED' as const,
      agent_state: 'IDLE' as const,
      caller_phone_masked: '+91 98765 *****',
      phone_verification_status: 'VERIFIED' as const,
      phone_confirmed: true,
      phone_confirmed_at: '2026-11-27T10:02:00Z',
      started_at: '2026-11-27T10:00:00Z',
      ended_at: '2026-11-27T10:05:00Z',
      duration_seconds: 300,
      disconnect_reason: 'CALLER_HUNG_UP',
      avg_stt_ttfb_ms: 220,
      avg_llm_ttfb_ms: 450,
      avg_tts_ttfb_ms: 180,
      total_turn_count: 6,
      interruption_count: 1,
      summary_text: 'Patient successfully scheduled appointment with Dr. Jenkins.',
      created_at: '2026-11-27T10:00:00Z',
      updated_at: '2026-11-27T10:05:00Z',
    },
  ];

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders call table and opens audit inspect modal with transcript and tools', async () => {
    vi.mocked(api.getCalls).mockResolvedValue({
      items: mockCalls,
      pagination: { total: 1, limit: 50, offset: 0, has_more: false },
    });

    vi.mocked(api.getCallDetail).mockResolvedValue({
      ...mockCalls[0],
      transcript_turns: [
        {
          id: 'turn-1',
          call_session_id: 'call-sess-1001',
          turn_index: 1,
          speaker: 'CALLER',
          text: 'Hello, I want to book an appointment with Dr. Jenkins.',
          is_final: true,
          was_interrupted: false,
          stt_latency_ms: 210,
          llm_ttfb_ms: null,
          tts_ttfb_ms: null,
          created_at: '2026-11-27T10:00:10Z',
          updated_at: '2026-11-27T10:00:10Z',
        },
        {
          id: 'turn-2',
          call_session_id: 'call-sess-1001',
          turn_index: 2,
          speaker: 'AGENT',
          text: 'I would be happy to help. May I have your phone number to verify your booking?',
          is_final: true,
          was_interrupted: false,
          stt_latency_ms: null,
          llm_ttfb_ms: 430,
          tts_ttfb_ms: 175,
          created_at: '2026-11-27T10:00:12Z',
          updated_at: '2026-11-27T10:00:12Z',
        },
      ],
      tool_executions: [
        {
          id: 'tool-exec-1',
          call_session_id: 'call-sess-1001',
          tool_call_id: 'call_check_avail',
          tool_name: 'check_doctor_availability',
          idempotency_key: null,
          request_summary: { doctor_id: 'doc-1', date_str: '2026-11-28' },
          response_summary: { available_slots: 3 },
          status: 'SUCCEEDED',
          error_code: null,
          started_at: '2026-11-27T10:00:15Z',
          completed_at: '2026-11-27T10:00:16Z',
          duration_ms: 85,
        },
      ],
    });

    renderWithProviders(<CallHistoryPage />);

    // Assert call row renders
    await waitFor(() => {
      expect(screen.getByText(/#call-ses/)).toBeInTheDocument();
      expect(screen.getByText(/\+91 98765 \*\*\*\*\*/)).toBeInTheDocument();
    });

    // Inspect button
    const inspectBtn = screen.getByRole('button', { name: /inspect/i });
    fireEvent.click(inspectBtn);

    // Modal should open
    await waitFor(() => {
      expect(screen.getByText('Voice Session Audit')).toBeInTheDocument();
      expect(screen.getByText('Caller')).toBeInTheDocument();
      expect(screen.getByText('Doctor Assistant')).toBeInTheDocument();
      expect(screen.getByText(/Hello, I want to book an appointment with Dr\. Jenkins/)).toBeInTheDocument();
    });

    // Switch to Tool Executions tab
    const toolsTab = screen.getByRole('button', { name: /tool executions/i });
    fireEvent.click(toolsTab);

    await waitFor(() => {
      expect(screen.getByText('check_doctor_availability')).toBeInTheDocument();
      expect(screen.getByText(/85ms/)).toBeInTheDocument();
    });
  });
});
