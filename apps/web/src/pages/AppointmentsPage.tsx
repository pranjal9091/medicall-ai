import { useState, useMemo } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  CalendarCheck2,
  Search,
  Filter,
  Eye,
  XCircle,
  AlertCircle,
  Clock,
  User,
  Building,
  CheckCircle2,
} from 'lucide-react';
import { api } from '../api/client';
import { StatusBadge } from '../components/StatusBadge';
import { Modal } from '../components/Modal';
import { EmptyState } from '../components/EmptyState';
import { formatDateTime } from '../lib/utils';
import type { AppointmentDTO } from '../types/api';

export function AppointmentsPage() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<string>('');
  const [doctorFilter, setDoctorFilter] = useState<string>('');
  const [selectedAppt, setSelectedAppt] = useState<AppointmentDTO | null>(null);
  const [cancelModalAppt, setCancelModalAppt] = useState<AppointmentDTO | null>(null);
  const [cancelReason, setCancelReason] = useState('');
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  // Fetch appointments list
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ['appointments', { status: statusFilter, doctorId: doctorFilter }],
    queryFn: () =>
      api.getAppointments({
        status: statusFilter || undefined,
        doctorId: doctorFilter || undefined,
        limit: 50,
      }),
  });

  // Fetch doctors for filter dropdown
  const { data: doctorsData } = useQuery({
    queryKey: ['doctors'],
    queryFn: () => api.getDoctors(),
  });

  // Cancel mutation
  const cancelMutation = useMutation({
    mutationFn: ({ id, reason }: { id: string; reason: string }) => api.cancelAppointment(id, reason),
    onSuccess: (cancelled) => {
      queryClient.invalidateQueries({ queryKey: ['appointments'] });
      queryClient.invalidateQueries({ queryKey: ['overview-metrics'] });
      queryClient.invalidateQueries({ queryKey: ['doctors'] });
      setCancelModalAppt(null);
      setCancelReason('');
      setActionError(null);
      setActionNotice(`Appointment ${cancelled.confirmation_code} has been successfully cancelled.`);
      setTimeout(() => setActionNotice(null), 5000);
    },
    onError: (err: Error) => {
      setActionError(`Cancellation failed: ${err.message}`);
    },
  });

  // Client-side search filtering by patient name or confirmation code
  const filteredAppointments = useMemo(() => {
    if (!data?.items) return [];
    if (!search.trim()) return data.items;
    const q = search.toLowerCase().trim();
    return data.items.filter(
      (a) =>
        (a.patient_name && a.patient_name.toLowerCase().includes(q)) ||
        (a.confirmation_code && a.confirmation_code.toLowerCase().includes(q)) ||
        (a.doctor_name && a.doctor_name.toLowerCase().includes(q))
    );
  }, [data?.items, search]);

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">Clinic Appointments</h1>
          <p className="text-xs text-slate-500 mt-1">
            Search, filter, inspect details, and manage confirmed patient appointments.
          </p>
        </div>
        <button
          onClick={() => refetch()}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-xs font-medium text-slate-700 transition-colors shadow-2xs self-start sm:self-auto"
        >
          Refresh Data
        </button>
      </div>

      {/* Notice / Error Banners */}
      {actionNotice && (
        <div className="p-3.5 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0" />
          <span>{actionNotice}</span>
        </div>
      )}
      {actionError && (
        <div className="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs flex items-center gap-2">
          <AlertCircle className="w-4 h-4 text-rose-600 shrink-0" />
          <span>{actionError}</span>
        </div>
      )}

      {/* Search and Filters Bar */}
      <div className="bg-white border border-slate-200 rounded-xl p-4 shadow-2xs flex flex-col md:flex-row gap-3">
        <div className="relative flex-1">
          <Search className="w-4 h-4 absolute left-3 top-2.5 text-slate-400" />
          <input
            type="text"
            placeholder="Search by patient name, confirmation code, or doctor..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-full pl-9 pr-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 focus:bg-white text-slate-900"
          />
        </div>

        <div className="flex items-center gap-3">
          <div className="flex items-center gap-1.5">
            <Filter className="w-3.5 h-3.5 text-slate-400" />
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="text-xs py-2 px-2.5 bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 text-slate-700"
            >
              <option value="">All Statuses</option>
              <option value="CONFIRMED">Confirmed</option>
              <option value="CANCELLED">Cancelled</option>
              <option value="COMPLETED">Completed</option>
            </select>
          </div>

          <select
            value={doctorFilter}
            onChange={(e) => setDoctorFilter(e.target.value)}
            className="text-xs py-2 px-2.5 bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 text-slate-700"
          >
            <option value="">All Doctors</option>
            {doctorsData?.items?.map((d) => (
              <option key={d.id} value={d.id}>
                {d.full_name} ({d.specialty})
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Appointments Table */}
      <div className="bg-white border border-slate-200 rounded-xl shadow-2xs overflow-hidden">
        {isLoading ? (
          <div className="p-12 text-center text-xs text-slate-400">Loading appointments directory...</div>
        ) : error ? (
          <div className="p-12 text-center text-xs text-rose-500">Failed to load appointments: {(error as Error).message}</div>
        ) : filteredAppointments.length === 0 ? (
          <EmptyState
            icon={CalendarCheck2}
            title="No appointments found"
            description="No appointments match your current search and filter criteria."
            actionText="Clear Filters"
            onAction={() => {
              setSearch('');
              setStatusFilter('');
              setDoctorFilter('');
            }}
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs text-slate-600">
              <thead className="bg-slate-50 text-[11px] uppercase font-semibold text-slate-500 border-b border-slate-100">
                <tr>
                  <th className="px-4 py-3">Confirmation Code</th>
                  <th className="px-4 py-3">Patient Name</th>
                  <th className="px-4 py-3">Doctor &amp; Specialty</th>
                  <th className="px-4 py-3">Date &amp; Time</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {filteredAppointments.map((appt) => (
                  <tr key={appt.id} className="hover:bg-slate-50/70 transition-colors">
                    <td className="px-4 py-3 font-mono font-semibold text-slate-900">
                      {appt.confirmation_code}
                    </td>
                    <td className="px-4 py-3">
                      <div className="font-medium text-slate-900">{appt.patient_name || 'Anonymous Patient'}</div>
                      <div className="text-[11px] text-slate-400">{appt.caller_phone_masked}</div>
                    </td>
                    <td className="px-4 py-3">
                      <div className="text-slate-900 font-medium">{appt.doctor_name}</div>
                      <div className="text-[11px] text-slate-400">{appt.specialty}</div>
                    </td>
                    <td className="px-4 py-3">
                      <div className="text-slate-800 font-medium">{formatDateTime(appt.start_at_utc)}</div>
                      <div className="text-[11px] text-slate-400">{appt.clinic_room}</div>
                    </td>
                    <td className="px-4 py-3">
                      <StatusBadge status={appt.status} size="sm" />
                    </td>
                    <td className="px-4 py-3 text-right space-x-2">
                      <button
                        onClick={() => setSelectedAppt(appt)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-slate-100 hover:bg-slate-200 text-slate-700 font-medium text-[11px] transition-colors"
                      >
                        <Eye className="w-3 h-3" /> View
                      </button>
                      {appt.status === 'CONFIRMED' && (
                        <button
                          onClick={() => setCancelModalAppt(appt)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-50 hover:bg-rose-100 text-rose-700 font-medium text-[11px] transition-colors"
                        >
                          <XCircle className="w-3 h-3" /> Cancel
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Appointment Detail Modal */}
      <Modal
        isOpen={selectedAppt !== null}
        onClose={() => setSelectedAppt(null)}
        title="Appointment Record"
        maxWidth="lg"
      >
        {selectedAppt && (
          <div className="space-y-4 text-xs">
            <div className="grid grid-cols-2 gap-3 p-3.5 rounded-lg bg-slate-50 border border-slate-100">
              <div>
                <span className="text-slate-400 block text-[11px]">Confirmation Code</span>
                <span className="font-mono font-bold text-slate-900 text-sm">{selectedAppt.confirmation_code}</span>
              </div>
              <div>
                <span className="text-slate-400 block text-[11px]">Status</span>
                <div className="mt-0.5">
                  <StatusBadge status={selectedAppt.status} size="sm" />
                </div>
              </div>
            </div>

            <div className="space-y-2.5 text-slate-600">
              <div className="flex items-center gap-2">
                <User className="w-4 h-4 text-slate-400 shrink-0" />
                <span className="font-semibold text-slate-900">{selectedAppt.patient_name || 'Patient'}</span>
                <span className="text-slate-400">({selectedAppt.caller_phone_masked})</span>
              </div>
              <div className="flex items-center gap-2">
                <Building className="w-4 h-4 text-slate-400 shrink-0" />
                <span>
                  {selectedAppt.doctor_name} &bull; {selectedAppt.specialty} &bull; Room {selectedAppt.clinic_room}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <Clock className="w-4 h-4 text-slate-400 shrink-0" />
                <span>
                  {formatDateTime(selectedAppt.start_at_utc)} &mdash; {formatDateTime(selectedAppt.end_at_utc)}
                </span>
              </div>
            </div>

            {selectedAppt.reason_for_visit && (
              <div className="p-3 rounded-lg bg-slate-50 text-slate-700 text-xs">
                <span className="font-semibold block mb-0.5 text-slate-900">Reason for Visit</span>
                {selectedAppt.reason_for_visit}
              </div>
            )}

            {selectedAppt.cancellation_reason && (
              <div className="p-3 rounded-lg bg-rose-50 border border-rose-100 text-rose-800 text-xs">
                <span className="font-semibold block mb-0.5 text-rose-900">Cancellation Record</span>
                {selectedAppt.cancellation_reason}
                {selectedAppt.cancelled_at && (
                  <span className="block text-[11px] text-rose-500 mt-1">
                    Cancelled at: {formatDateTime(selectedAppt.cancelled_at)}
                  </span>
                )}
              </div>
            )}

            <div className="pt-3 border-t border-slate-100 flex justify-end">
              <button
                onClick={() => setSelectedAppt(null)}
                className="px-4 py-2 rounded-lg bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs font-semibold"
              >
                Close
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Cancellation Confirmation Modal */}
      <Modal
        isOpen={cancelModalAppt !== null}
        onClose={() => setCancelModalAppt(null)}
        title="Confirm Appointment Cancellation"
        maxWidth="md"
      >
        {cancelModalAppt && (
          <div className="space-y-4 text-xs">
            <div className="p-3 rounded-lg bg-amber-50 border border-amber-200 text-amber-800 flex items-start gap-2.5">
              <AlertCircle className="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
              <div>
                Are you sure you want to cancel appointment{' '}
                <strong className="font-mono">{cancelModalAppt.confirmation_code}</strong> for{' '}
                <strong>{cancelModalAppt.patient_name || 'Patient'}</strong> with{' '}
                <strong>{cancelModalAppt.doctor_name}</strong>?
                <p className="mt-1 text-[11px]">This will release the appointment slot back to the clinic pool.</p>
              </div>
            </div>

            <div>
              <label className="block font-medium text-slate-700 mb-1">Cancellation Reason</label>
              <input
                type="text"
                placeholder="e.g., Patient requested cancellation / schedule conflict"
                value={cancelReason}
                onChange={(e) => setCancelReason(e.target.value)}
                className="w-full px-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 text-slate-900"
              />
            </div>

            <div className="pt-3 border-t border-slate-100 flex items-center justify-end gap-2">
              <button
                onClick={() => setCancelModalAppt(null)}
                className="px-3.5 py-2 rounded-lg bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs font-medium"
              >
                Keep Appointment
              </button>
              <button
                onClick={() =>
                  cancelMutation.mutate({
                    id: cancelModalAppt.id,
                    reason: cancelReason || 'Cancelled by staff via dashboard',
                  })
                }
                disabled={cancelMutation.isPending}
                className="px-3.5 py-2 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold disabled:opacity-50"
              >
                {cancelMutation.isPending ? 'Cancelling...' : 'Confirm Cancellation'}
              </button>
            </div>
          </div>
        )}
      </Modal>
    </div>
  );
}
