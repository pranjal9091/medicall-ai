import { useState, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  UserRound,
  Building,
  Clock,
  Calendar,
  Stethoscope,
  Search,
  AlertTriangle,
} from 'lucide-react';
import { api } from '../api/client';
import { Modal } from '../components/Modal';
import { StatusBadge } from '../components/StatusBadge';
import { EmptyState } from '../components/EmptyState';
import type { DoctorSummary } from '../types/api';

export function DoctorsPage() {
  const [search, setSearch] = useState('');
  const [specialtyFilter, setSpecialtyFilter] = useState('');
  const [selectedDoctorId, setSelectedDoctorId] = useState<string | null>(null);

  const { data, isLoading, error } = useQuery({
    queryKey: ['doctors'],
    queryFn: () => api.getDoctors(),
  });

  const { data: doctorDetail, isLoading: detailLoading } = useQuery({
    queryKey: ['doctor-detail', selectedDoctorId],
    queryFn: () => api.getDoctorDetail(selectedDoctorId!),
    enabled: selectedDoctorId !== null,
  });

  const specialties = useMemo(() => {
    if (!data?.items) return [];
    return Array.from(new Set(data.items.map((d) => d.specialty))).sort();
  }, [data?.items]);

  const filteredDoctors = useMemo(() => {
    if (!data?.items) return [];
    return data.items.filter((doc) => {
      const matchSearch =
        !search.trim() ||
        doc.full_name.toLowerCase().includes(search.toLowerCase().trim()) ||
        doc.specialty.toLowerCase().includes(search.toLowerCase().trim());
      const matchSpecialty = !specialtyFilter || doc.specialty === specialtyFilter;
      return matchSearch && matchSpecialty;
    });
  }, [data?.items, search, specialtyFilter]);

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-xl font-bold tracking-tight text-slate-900">Physicians &amp; Specialists Directory</h1>
        <p className="text-xs text-slate-500 mt-1">
          Review physician specialties, clinical rooms, consultation schedules, and available appointment slots.
        </p>
      </div>

      {/* Filter Bar */}
      <div className="bg-white border border-slate-200 rounded-xl p-4 shadow-2xs flex flex-col sm:flex-row gap-3">
        <div className="relative flex-1">
          <Search className="w-4 h-4 absolute left-3 top-2.5 text-slate-400" />
          <input
            type="text"
            placeholder="Search by physician name or clinical specialty..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-full pl-9 pr-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 focus:bg-white text-slate-900"
          />
        </div>

        <select
          value={specialtyFilter}
          onChange={(e) => setSpecialtyFilter(e.target.value)}
          className="text-xs py-2 px-2.5 bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-teal-500 text-slate-700"
        >
          <option value="">All Specialties</option>
          {specialties.map((spec) => (
            <option key={spec} value={spec}>
              {spec}
            </option>
          ))}
        </select>
      </div>

      {/* Doctor Cards Grid */}
      {error ? (
        <div className="p-4 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 text-rose-600 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p className="font-semibold">Failed to load physicians directory</p>
            <p className="mt-0.5">{(error as Error).message}</p>
          </div>
        </div>
      ) : isLoading ? (
        <div className="p-12 text-center text-xs text-slate-400 bg-white rounded-xl border border-slate-200">
          Loading physician directory...
        </div>
      ) : filteredDoctors.length === 0 ? (
        <EmptyState
          icon={UserRound}
          title="No physicians found"
          description="Try adjusting your search criteria or specialty filters."
          actionText="Reset Filters"
          onAction={() => {
            setSearch('');
            setSpecialtyFilter('');
          }}
        />
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
          {filteredDoctors.map((doc: DoctorSummary) => (
            <div
              key={doc.id}
              className="bg-white border border-slate-200 rounded-xl p-5 shadow-2xs hover:border-slate-300 transition-all flex flex-col justify-between"
            >
              <div className="space-y-3">
                <div className="flex items-start justify-between">
                  <div className="w-10 h-10 rounded-xl bg-teal-50 border border-teal-100 text-teal-700 flex items-center justify-center font-bold">
                    <Stethoscope className="w-5 h-5 text-teal-600" />
                  </div>
                  <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200">
                    Active On Duty
                  </span>
                </div>

                <div>
                  <h3 className="text-sm font-bold text-slate-900">{doc.full_name}</h3>
                  <span className="text-xs font-medium text-teal-600">{doc.specialty}</span>
                </div>

                <div className="space-y-1.5 text-xs text-slate-500">
                  <div className="flex items-center gap-2">
                    <Building className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                    <span>{doc.clinic_room}</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Clock className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                    <span>{doc.slot_duration_minutes} min consultation slot</span>
                  </div>
                </div>
              </div>

              <div className="mt-5 pt-4 border-t border-slate-100 flex items-center justify-between">
                <span className="text-[11px] text-slate-400 font-mono">Timezone: {doc.timezone}</span>
                <button
                  onClick={() => setSelectedDoctorId(doc.id)}
                  className="px-3 py-1.5 rounded-lg bg-teal-600 hover:bg-teal-700 text-white text-xs font-medium transition-colors"
                >
                  View Profile &amp; Slots
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Doctor Detail & Available Slots Modal */}
      <Modal
        isOpen={selectedDoctorId !== null}
        onClose={() => setSelectedDoctorId(null)}
        title={doctorDetail?.full_name || 'Physician Profile'}
        maxWidth="lg"
      >
        {detailLoading ? (
          <div className="p-8 text-center text-xs text-slate-400">Loading physician details &amp; slots...</div>
        ) : doctorDetail ? (
          <div className="space-y-5 text-xs">
            <div className="p-4 rounded-xl bg-slate-50 border border-slate-100 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-bold text-teal-700">{doctorDetail.specialty}</span>
                <span className="text-slate-500 text-[11px]">{doctorDetail.clinic_room}</span>
              </div>
              <p className="text-xs text-slate-600 leading-relaxed">{doctorDetail.bio}</p>
            </div>

            <div>
              <div className="flex items-center justify-between mb-2">
                <h4 className="font-semibold text-slate-900 flex items-center gap-1.5">
                  <Calendar className="w-4 h-4 text-teal-600" />
                  Upcoming Available Slots
                </h4>
                <span className="text-[11px] text-slate-400">
                  {doctorDetail.upcoming_available_slots?.length ?? 0} slots open
                </span>
              </div>

              {!doctorDetail.upcoming_available_slots?.length ? (
                <div className="p-4 text-center rounded-lg border border-dashed border-slate-200 text-slate-400 text-xs">
                  No upcoming available slots for this physician at the moment.
                </div>
              ) : (
                <div className="max-h-60 overflow-y-auto border border-slate-200 rounded-lg divide-y divide-slate-100">
                  {doctorDetail.upcoming_available_slots.map((slot) => (
                    <div key={slot.slot_id} className="p-3 flex items-center justify-between hover:bg-slate-50">
                      <div>
                        <div className="font-medium text-slate-800">{slot.start_at_local}</div>
                        <div className="text-[11px] text-slate-400">Room: {slot.clinic_room}</div>
                      </div>
                      <StatusBadge status="AVAILABLE" size="sm" />
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="pt-3 border-t border-slate-100 flex justify-end">
              <button
                onClick={() => setSelectedDoctorId(null)}
                className="px-4 py-2 rounded-lg bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs font-semibold"
              >
                Close
              </button>
            </div>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}
