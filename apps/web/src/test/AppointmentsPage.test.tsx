import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { AppointmentsPage } from '../pages/AppointmentsPage';
import { renderWithProviders } from './test-utils';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getAppointments: vi.fn(),
    getDoctors: vi.fn(),
    cancelAppointment: vi.fn(),
  },
}));

describe('AppointmentsPage Component', () => {
  const mockAppointments = [
    {
      id: 'appt-1',
      confirmation_code: 'MC-2020',
      status: 'CONFIRMED' as const,
      doctor_id: 'doc-1',
      doctor_name: 'Dr. Sarah Jenkins',
      specialty: 'Cardiology',
      clinic_room: 'Room 101',
      slot_id: 'slot-1',
      start_at_utc: '2026-11-29T10:00:00Z',
      end_at_utc: '2026-11-29T10:30:00Z',
      start_at_local: '2026-11-29 10:00',
      end_at_local: '2026-11-29 10:30',
      caller_phone_masked: '+91 99999 *****',
      patient_name: 'Amit Patel',
      reason_for_visit: 'Chest pain',
      booked_via_call_id: 'call-1',
      cancelled_via_call_id: null,
      cancellation_reason: null,
      cancelled_at: null,
      created_at: '2026-11-27T08:00:00Z',
    },
  ];

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders appointment records and opens cancellation modal', async () => {
    vi.mocked(api.getAppointments).mockResolvedValue({
      items: mockAppointments,
      pagination: { total: 1, limit: 50, offset: 0, has_more: false },
    });
    vi.mocked(api.getDoctors).mockResolvedValue({
      items: [],
      pagination: { total: 0, limit: 100, offset: 0, has_more: false },
    });
    vi.mocked(api.cancelAppointment).mockResolvedValue({
      ...mockAppointments[0],
      status: 'CANCELLED',
      cancellation_reason: 'Patient requested',
      cancelled_at: '2026-11-27T12:00:00Z',
    });

    renderWithProviders(<AppointmentsPage />);

    // Wait for row to appear
    await waitFor(() => {
      expect(screen.getByText('Amit Patel')).toBeInTheDocument();
      expect(screen.getByText(/MC-2020/)).toBeInTheDocument();
      expect(screen.getByText(/Nov\s+2026/i)).toBeInTheDocument();
    });

    // Click cancel button on the row
    const cancelBtn = screen.getByRole('button', { name: /cancel/i });
    expect(cancelBtn).toBeInTheDocument();
    fireEvent.click(cancelBtn);

    // Modal should appear
    expect(screen.getByText('Confirm Appointment Cancellation')).toBeInTheDocument();
    expect(screen.getByText(/Are you sure you want to cancel appointment/)).toBeInTheDocument();

    // Confirm cancellation
    const confirmBtn = screen.getByRole('button', { name: /confirm cancellation/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(api.cancelAppointment).toHaveBeenCalledWith('appt-1', expect.any(String));
    });
  });
});
