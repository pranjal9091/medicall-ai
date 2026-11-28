import { cn } from '../lib/utils';
import type { AppointmentStatus, CallSessionStatus, PhoneVerificationState } from '../types/api';

interface StatusBadgeProps {
  status: AppointmentStatus | CallSessionStatus | PhoneVerificationState | string;
  size?: 'sm' | 'md';
}

export function StatusBadge({ status, size = 'md' }: StatusBadgeProps) {
  const norm = status?.toUpperCase() || '';

  let colorClasses = 'bg-slate-100 text-slate-700 border-slate-200';
  let dotColor = 'bg-slate-400';

  if (norm === 'CONFIRMED' || norm === 'VERIFIED' || norm === 'COMPLETED' || norm === 'AVAILABLE' || norm === 'SUCCEEDED') {
    colorClasses = 'bg-emerald-50 text-emerald-700 border-emerald-200';
    dotColor = 'bg-emerald-500';
  } else if (
    norm === 'ACTIVE' ||
    norm === 'CONNECTING' ||
    norm === 'SPEAKING' ||
    norm === 'LISTENING' ||
    norm === 'PROCESSING' ||
    norm === 'EXECUTING_TOOL' ||
    norm === 'STARTED'
  ) {
    colorClasses = 'bg-teal-50 text-teal-700 border-teal-200 animate-pulse';
    dotColor = 'bg-teal-500';
  } else if (norm === 'CANCELLED' || norm === 'FAILED' || norm === 'REJECTED' || norm === 'BLOCKED') {
    colorClasses = 'bg-rose-50 text-rose-700 border-rose-200';
    dotColor = 'bg-rose-500';
  } else if (
    norm === 'DISCONNECTED' ||
    norm === 'ENDING' ||
    norm === 'TIMED_OUT' ||
    norm === 'AWAITING_REPETITION' ||
    norm === 'AWAITING_CALLER_CONFIRMATION'
  ) {
    colorClasses = 'bg-amber-50 text-amber-700 border-amber-200';
    dotColor = 'bg-amber-500';
  }

  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 font-medium border rounded-full capitalize',
        size === 'sm' ? 'px-2 py-0.5 text-xs' : 'px-2.5 py-1 text-xs',
        colorClasses
      )}
    >
      <span className={cn('w-1.5 h-1.5 rounded-full', dotColor)} />
      {norm.toLowerCase().replace(/_/g, ' ')}
    </span>
  );
}
