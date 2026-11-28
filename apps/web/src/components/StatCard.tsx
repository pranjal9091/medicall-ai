import { cn } from '../lib/utils';
import type { LucideIcon } from 'lucide-react';

interface StatCardProps {
  title: string;
  value: number | string;
  subtitle?: string;
  icon: LucideIcon;
  trend?: string;
  tone?: 'default' | 'success' | 'warning' | 'teal';
}

export function StatCard({ title, value, subtitle, icon: Icon, tone = 'default' }: StatCardProps) {
  let iconBg = 'bg-slate-100 text-slate-700';
  if (tone === 'teal') iconBg = 'bg-teal-50 text-teal-700 border border-teal-100';
  if (tone === 'success') iconBg = 'bg-emerald-50 text-emerald-700 border border-emerald-100';
  if (tone === 'warning') iconBg = 'bg-amber-50 text-amber-700 border border-amber-100';

  return (
    <div className="bg-white border border-slate-200 rounded-xl p-5 shadow-sm hover:border-slate-300 transition-colors">
      <div className="flex items-center justify-between">
        <span className="text-sm font-medium text-slate-500">{title}</span>
        <div className={cn('w-9 h-9 rounded-lg flex items-center justify-center', iconBg)}>
          <Icon className="w-4 h-4" />
        </div>
      </div>
      <div className="mt-3">
        <span className="text-2xl font-bold tracking-tight text-slate-900">{value}</span>
      </div>
      {subtitle && <p className="mt-1 text-xs text-slate-500">{subtitle}</p>}
    </div>
  );
}
