import { NavLink, Outlet } from 'react-router-dom';
import {
  LayoutDashboard,
  Mic,
  CalendarCheck2,
  UserRound,
  History,
  Activity,
  Radio,
} from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../api/client';
import { cn } from '../lib/utils';
import { useRealtimeEvents } from '../hooks/useRealtimeEvents';

const navItems = [
  { to: '/', label: 'Overview', icon: LayoutDashboard },
  { to: '/voice', label: 'Live Voice Assistant', icon: Mic },
  { to: '/appointments', label: 'Appointments', icon: CalendarCheck2 },
  { to: '/doctors', label: 'Doctors', icon: UserRound },
  { to: '/calls', label: 'Call History', icon: History },
];

export function Layout() {
  const { status: wsStatus } = useRealtimeEvents();
  const { data: apiHealth, isError: apiHealthError } = useQuery({
    queryKey: ['api-health'],
    queryFn: () => api.getApiHealth(),
    retry: 0,
    refetchInterval: 15000,
  });

  const isApiOnline = apiHealth?.status === 'ok' && !apiHealthError;
  const statusLabel =
    wsStatus === 'connected' && isApiOnline
      ? 'Realtime Live'
      : isApiOnline
        ? 'API Online'
        : wsStatus === 'connecting'
          ? 'Connecting...'
          : 'Backend Offline';

  return (
    <div className="min-h-screen bg-slate-50 flex flex-col font-sans">
      {/* Top Header */}
      <header className="sticky top-0 z-40 bg-white/95 backdrop-blur-md border-b border-slate-200">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
          <div className="flex items-center justify-between h-16">
            <div className="flex items-center gap-3">
              <div className="w-9 h-9 rounded-xl bg-teal-600 flex items-center justify-center text-white font-bold shadow-sm shadow-teal-500/20">
                <Activity className="w-5 h-5 text-white" />
              </div>
              <div>
                <div className="flex items-center gap-2">
                  <span className="text-base font-semibold text-slate-900 tracking-tight">MediCall AI</span>
                  <span className="text-[10px] uppercase font-bold tracking-wider px-1.5 py-0.5 rounded bg-teal-50 text-teal-700 border border-teal-200">
                    Clinical Voice OS
                  </span>
                </div>
                <p className="text-xs text-slate-500 hidden sm:block">Healthcare Appointment &amp; Reception Assistant</p>
              </div>
            </div>

            {/* Right Header Status Indicators */}
            <div className="flex items-center gap-4">
              <div className="flex items-center gap-2 px-3 py-1 rounded-full bg-slate-100 border border-slate-200 text-xs">
                <Radio
                  className={cn(
                    'w-3.5 h-3.5',
                    wsStatus === 'connected' && isApiOnline
                      ? 'text-emerald-500 animate-pulse'
                      : isApiOnline
                        ? 'text-teal-500'
                        : 'text-rose-500'
                  )}
                />
                <span className="text-slate-600 font-medium">{statusLabel}</span>
              </div>
            </div>
          </div>

          {/* Navigation Bar */}
          <nav className="flex space-x-1 border-t border-slate-100 overflow-x-auto py-1 scrollbar-none">
            {navItems.map((item) => {
              const Icon = item.icon;
              return (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.to === '/'}
                  className={({ isActive }) =>
                    cn(
                      'flex items-center gap-2 px-3.5 py-2 text-xs font-medium rounded-lg transition-colors whitespace-nowrap',
                      isActive
                        ? 'bg-teal-50 text-teal-800 font-semibold border border-teal-200 shadow-2xs'
                        : 'text-slate-600 hover:text-slate-900 hover:bg-slate-100'
                    )
                  }
                >
                  <Icon className="w-4 h-4" />
                  {item.label}
                </NavLink>
              );
            })}
          </nav>
        </div>
      </header>

      {/* Main Content Viewport */}
      <main className="flex-1 max-w-7xl w-full mx-auto px-4 sm:px-6 lg:px-8 py-6">
        <Outlet />
      </main>

      {/* Footer */}
      <footer className="border-t border-slate-200 bg-white py-4 text-center text-xs text-slate-400">
        MediCall AI Healthcare Platform &copy; 2026. Certified PII Redaction &amp; Verified Voice Booking.
      </footer>
    </div>
  );
}
