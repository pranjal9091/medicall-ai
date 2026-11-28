import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { OverviewPage } from '../pages/OverviewPage';
import { renderWithProviders } from './test-utils';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getOverviewMetrics: vi.fn(),
    getAppointments: vi.fn(),
    getDoctors: vi.fn(),
    getToolActivity: vi.fn(),
  },
}));

describe('OverviewPage Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders KPI metrics and recent appointments correctly', async () => {
    vi.mocked(api.getOverviewMetrics).mockResolvedValue({
      total_appointments: 42,
      confirmed_appointments: 35,
      cancelled_appointments: 7,
      todays_appointments: 5,
      active_calls: 2,
      completed_calls: 38,
      failed_calls: 2,
      generated_at_utc: '2026-11-27T10:00:00Z',
    });

    vi.mocked(api.getAppointments).mockResolvedValue({
      items: [
        {
          id: 'appt-1234',
          confirmation_code: 'MC-1010',
          status: 'CONFIRMED',
          doctor_id: 'doc-1',
          doctor_name: 'Dr. Sarah Jenkins',
          specialty: 'Cardiology',
          clinic_room: 'Suite 401',
          slot_id: 'slot-1',
          start_at_utc: '2026-11-28T09:00:00Z',
          end_at_utc: '2026-11-28T09:30:00Z',
          start_at_local: '2026-11-28 09:00',
          end_at_local: '2026-11-28 09:30',
          caller_phone_masked: '+91 98765 *****',
          patient_name: 'Rajesh Sharma',
          reason_for_visit: 'Routine checkup',
          booked_via_call_id: 'call-1',
          cancelled_via_call_id: null,
          cancellation_reason: null,
          cancelled_at: null,
          created_at: '2026-11-27T10:00:00Z',
        },
      ],
      pagination: { total: 1, limit: 5, offset: 0, has_more: false },
    });

    vi.mocked(api.getDoctors).mockResolvedValue({
      items: [
        {
          id: 'doc-1',
          slug: 'dr-sarah-jenkins',
          full_name: 'Dr. Sarah Jenkins',
          specialty: 'Cardiology',
          clinic_room: 'Suite 401',
          timezone: 'Asia/Kolkata',
          slot_duration_minutes: 30,
          is_active: true,
        },
      ],
      pagination: { total: 1, limit: 100, offset: 0, has_more: false },
    });

    vi.mocked(api.getToolActivity).mockResolvedValue({
      items: [],
      pagination: { total: 0, limit: 10, offset: 0, has_more: false },
    });

    renderWithProviders(<OverviewPage />);

    // Assert header is present
    expect(screen.getByText('Clinic Dashboard Overview')).toBeInTheDocument();

    // Assert KPI metrics render
    await waitFor(() => {
      expect(screen.getByText('42')).toBeInTheDocument();
      expect(screen.getByText('35 confirmed bookings')).toBeInTheDocument();
      expect(screen.getByText('5')).toBeInTheDocument();
    });

    // Assert recent appointment table row
    expect(screen.getByText('Rajesh Sharma')).toBeInTheDocument();
    expect(screen.getByText(/Dr\. Sarah Jenkins/)).toBeInTheDocument();
    expect(screen.getByText(/MC-1010/)).toBeInTheDocument();
    expect(screen.getByText(/Nov\s+2026/i)).toBeInTheDocument();
  });
});
