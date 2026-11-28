import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { DoctorsPage } from '../pages/DoctorsPage';
import { renderWithProviders } from './test-utils';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getDoctors: vi.fn(),
    getDoctorDetail: vi.fn(),
  },
}));

describe('DoctorsPage Component', () => {
  const mockDoctors = [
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
    {
      id: 'doc-2',
      slug: 'dr-michael-chen',
      full_name: 'Dr. Michael Chen',
      specialty: 'Pediatrics',
      clinic_room: 'Suite 203',
      timezone: 'Asia/Kolkata',
      slot_duration_minutes: 15,
      is_active: true,
    },
  ];

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders physician cards and opens schedule detail modal', async () => {
    vi.mocked(api.getDoctors).mockResolvedValue({
      items: mockDoctors,
      pagination: { total: 2, limit: 100, offset: 0, has_more: false },
    });

    vi.mocked(api.getDoctorDetail).mockResolvedValue({
      ...mockDoctors[0],
      bio: 'Board-certified cardiologist specializing in adult cardiovascular health.',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      upcoming_available_slots: [
        {
          slot_id: 'slot-101',
          doctor_id: 'doc-1',
          doctor_name: 'Dr. Sarah Jenkins',
          specialty: 'Cardiology',
          clinic_room: 'Suite 401',
          timezone: 'Asia/Kolkata',
          start_at_utc: '2026-11-28T09:00:00Z',
          end_at_utc: '2026-11-28T09:30:00Z',
          start_at_local: '2026-11-28 09:00',
          end_at_local: '2026-11-28 09:30',
          status: 'AVAILABLE',
        },
      ],
    });

    renderWithProviders(<DoctorsPage />);

    // Assert cards render
    await waitFor(() => {
      expect(screen.getByText('Dr. Sarah Jenkins')).toBeInTheDocument();
      expect(screen.getByText('Dr. Michael Chen')).toBeInTheDocument();
    });

    // Click on Dr. Sarah Jenkins card / View Profile & Slots button
    const scheduleBtn = screen.getAllByRole('button', { name: /view profile & slots/i })[0];
    fireEvent.click(scheduleBtn);

    // Modal should appear
    await waitFor(() => {
      expect(screen.getByText(/Board-certified cardiologist/)).toBeInTheDocument();
      expect(screen.getByText('Upcoming Available Slots')).toBeInTheDocument();
      expect(screen.getByText(/09:00/)).toBeInTheDocument();
    });
  });
});
