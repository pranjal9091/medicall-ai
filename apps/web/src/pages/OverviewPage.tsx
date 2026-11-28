import { useQuery } from '@tanstack/react-query';
import {
  Calendar,
  CalendarCheck,
  Clock,
  PhoneCall,
  UserRound,
  Wrench,
  ArrowUpRight,
  AlertTriangle,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import { StatCard } from '../components/StatCard';
import { StatusBadge } from '../components/StatusBadge';
import { formatDateTime } from '../lib/utils';

export function OverviewPage() {
  const { data: metrics, isLoading: metricsLoading, error: metricsError } = useQuery({
    queryKey: ['overview-metrics'],
    queryFn: () => api.getOverviewMetrics(),
    refetchInterval: 10000,
  });

  const { data: apptsData, isLoading: apptsLoading, error: apptsError } = useQuery({
    queryKey: ['appointments', { limit: 5 }],
    queryFn: () => api.getAppointments({ limit: 5 }),
  });

  const { data: toolActivity, isLoading: toolLoading, error: toolError } = useQuery({
    queryKey: ['tool-activity', { limit: 6 }],
    queryFn: () => api.getToolActivity(6),
  });

  const { data: doctorsData, error: doctorsError } = useQuery({
    queryKey: ['doctors'],
    queryFn: () => api.getDoctors(),
  });

  const activeDoctorsCount = doctorsData?.items?.filter((d) => d.is_active)?.length ?? 0;
  const backendError = metricsError || apptsError || doctorsError || toolError;

  return (
    <div className="space-y-6">
      {/* Page Title */}
      <div>
        <h1 className="text-xl font-bold tracking-tight text-slate-900">Clinic Dashboard Overview</h1>
        <p className="text-xs text-slate-500 mt-1">
          Live statistics, real-time appointment volume, and AI tool execution activity.
        </p>
      </div>

      {backendError && (
        <div className="p-4 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 text-rose-600 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p className="font-semibold">Backend API Unavailable</p>
            <p className="mt-0.5">{(backendError as Error).message}</p>
          </div>
        </div>
      )}

      {/* KPI Cards Grid */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <StatCard
          title="Total Appointments"
          value={metricsLoading ? '—' : (metrics?.total_appointments ?? 0)}
          subtitle={`${metrics?.confirmed_appointments ?? 0} confirmed bookings`}
          icon={Calendar}
          tone="teal"
        />
        <StatCard
          title="Today's Appointments"
          value={metricsLoading ? '—' : (metrics?.todays_appointments ?? 0)}
          subtitle="Scheduled for today"
          icon={Clock}
          tone="success"
        />
        <StatCard
          title="Available Doctors"
          value={activeDoctorsCount || '—'}
          subtitle="On clinical duty"
          icon={UserRound}
          tone="default"
        />
        <StatCard
          title="Voice Call Sessions"
          value={metricsLoading ? '—' : (metrics?.completed_calls ?? 0) + (metrics?.active_calls ?? 0)}
          subtitle={`${metrics?.active_calls ?? 0} active, ${metrics?.cancelled_appointments ?? 0} cancellations`}
          icon={PhoneCall}
          tone="warning"
        />
      </div>

      {/* Two Column Section: Recent Appointments & Tool Activity */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left Column (2 spans): Recent Appointments */}
        <div className="lg:col-span-2 bg-white border border-slate-200 rounded-xl shadow-2xs overflow-hidden">
          <div className="p-4 border-b border-slate-100 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <CalendarCheck className="w-4 h-4 text-teal-600" />
              <h2 className="text-sm font-semibold text-slate-900">Recent Appointments</h2>
            </div>
            <Link
              to="/appointments"
              className="text-xs font-medium text-teal-600 hover:text-teal-700 inline-flex items-center gap-1"
            >
              View all <ArrowUpRight className="w-3.5 h-3.5" />
            </Link>
          </div>

          {apptsLoading ? (
            <div className="p-8 text-center text-xs text-slate-400">Loading appointments...</div>
          ) : !apptsData?.items?.length ? (
            <div className="p-8 text-center text-xs text-slate-500">No appointments recorded yet.</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs text-slate-600">
                <thead className="bg-slate-50 text-[11px] uppercase font-semibold text-slate-500 border-b border-slate-100">
                  <tr>
                    <th className="px-4 py-3">Patient / Code</th>
                    <th className="px-4 py-3">Doctor</th>
                    <th className="px-4 py-3">Slot Time</th>
                    <th className="px-4 py-3">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {apptsData.items.map((appt) => (
                    <tr key={appt.id} className="hover:bg-slate-50/70 transition-colors">
                      <td className="px-4 py-3">
                        <div className="font-medium text-slate-900">{appt.patient_name || 'Patient'}</div>
                        <div className="text-[11px] font-mono text-slate-400">{appt.confirmation_code}</div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="text-slate-900 font-medium">{appt.doctor_name}</div>
                        <div className="text-[11px] text-slate-400">{appt.specialty}</div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="text-slate-700">{formatDateTime(appt.start_at_utc)}</div>
                        <div className="text-[11px] text-slate-400">{appt.clinic_room}</div>
                      </td>
                      <td className="px-4 py-3">
                        <StatusBadge status={appt.status} size="sm" />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {/* Right Column (1 span): Real-time Tool Activity */}
        <div className="bg-white border border-slate-200 rounded-xl shadow-2xs overflow-hidden flex flex-col">
          <div className="p-4 border-b border-slate-100 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Wrench className="w-4 h-4 text-teal-600" />
              <h2 className="text-sm font-semibold text-slate-900">AI Tool Activity</h2>
            </div>
            <span className="text-[10px] uppercase font-bold text-slate-400 bg-slate-100 px-1.5 py-0.5 rounded">
              Telemetry
            </span>
          </div>

          <div className="p-4 flex-1 overflow-y-auto divide-y divide-slate-100">
            {toolLoading ? (
              <div className="py-6 text-center text-xs text-slate-400">Loading tool executions...</div>
            ) : !toolActivity?.items?.length ? (
              <div className="py-6 text-center text-xs text-slate-500">No tool calls executed yet.</div>
            ) : (
              toolActivity.items.map((tool) => (
                <div key={tool.id} className="py-2.5 first:pt-0 last:pb-0">
                  <div className="flex items-center justify-between">
                    <span className="font-mono text-xs font-semibold text-slate-800">
                      {tool.tool_name.replace(/_/g, ' ')}
                    </span>
                    <StatusBadge status={tool.status} size="sm" />
                  </div>
                  <div className="mt-1 flex items-center justify-between text-[11px] text-slate-400">
                    <span>Duration: {tool.duration_ms ? `${tool.duration_ms}ms` : '—'}</span>
                    <span>{formatDateTime(tool.started_at)}</span>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
