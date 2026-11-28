import { useState, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  PhoneCall,
  Search,
  Filter,
  RefreshCw,
  Activity,
  Wrench,
  Eye,
  MessageSquare,
  AlertTriangle,
} from 'lucide-react';
import { api } from '../api/client';
import { StatusBadge } from '../components/StatusBadge';
import { Modal } from '../components/Modal';
import { EmptyState } from '../components/EmptyState';
import { formatDateTime, formatDuration } from '../lib/utils';
import type { CallSessionStatus, CallSummaryDTO } from '../types/api';

export const CallHistoryPage: React.FC = () => {
  const [statusFilter, setStatusFilter] = useState<string>('ALL');
  const [searchTerm, setSearchTerm] = useState<string>('');
  const [selectedCallId, setSelectedCallId] = useState<string | null>(null);
  const [activeModalTab, setActiveModalTab] = useState<'transcript' | 'tools' | 'telemetry'>('transcript');

  // Fetch calls query
  const {
    data: callListData,
    isLoading,
    isFetching,
    error,
    refetch,
  } = useQuery({
    queryKey: ['calls', statusFilter],
    queryFn: () =>
      api.getCalls({
        status: statusFilter === 'ALL' ? undefined : statusFilter,
        limit: 50,
      }),
  });

  // Fetch call detail query when modal is open
  const { data: callDetail, isLoading: isLoadingDetail } = useQuery({
    queryKey: ['call-detail', selectedCallId],
    queryFn: () => (selectedCallId ? api.getCallDetail(selectedCallId) : null),
    enabled: Boolean(selectedCallId),
  });

  // Filter by search query (phone or id)
  const filteredCalls = useMemo(() => {
    const list = callListData?.items ?? [];
    if (!searchTerm.trim()) return list;
    const q = searchTerm.toLowerCase();
    return list.filter((c: CallSummaryDTO) => {
      const phoneMatch = c.caller_phone_masked?.toLowerCase().includes(q) ?? false;
      const idMatch = c.id.toLowerCase().includes(q);
      const summaryMatch = c.summary_text?.toLowerCase().includes(q) ?? false;
      return phoneMatch || idMatch || summaryMatch;
    });
  }, [callListData?.items, searchTerm]);

  return (
    <div className="space-y-8">
      {/* Page Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 border-b border-slate-200 pb-5">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Voice Call Sessions</h1>
          <p className="text-sm text-slate-500 mt-1">
            Audit conversational turns, latency metrics (STT/LLM/TTS), tool executions, and caller verification states.
          </p>
        </div>
        <button
          onClick={() => refetch()}
          disabled={isFetching}
          className="inline-flex items-center gap-2 px-3.5 py-2 text-sm font-medium text-slate-700 bg-white border border-slate-200 rounded-lg hover:bg-slate-50 transition shadow-sm self-start md:self-auto disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${isFetching ? 'animate-spin text-teal-600' : ''}`} />
          Refresh
        </button>
      </div>

      {/* Filter and Search Bar */}
      <div className="flex flex-col sm:flex-row gap-4">
        <div className="relative flex-1">
          <Search className="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400" />
          <input
            type="text"
            placeholder="Search by caller phone (+91...), call session ID, or summary..."
            value={searchTerm}
            onChange={(e) => setSearchTerm(e.target.value)}
            className="w-full pl-10 pr-4 py-2 border border-slate-200 rounded-lg text-sm bg-white focus:outline-none focus:ring-2 focus:ring-teal-500/20 focus:border-teal-600 text-slate-800 placeholder-slate-400"
          />
        </div>

        <div className="flex items-center gap-2">
          <Filter className="w-4 h-4 text-slate-400" />
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="border border-slate-200 rounded-lg px-3 py-2 text-sm bg-white text-slate-700 focus:outline-none focus:ring-2 focus:ring-teal-500/20 focus:border-teal-600"
          >
            <option value="ALL">All Session States</option>
            <option value="ACTIVE">Active Calls</option>
            <option value="COMPLETED">Completed</option>
            <option value="DISCONNECTED">Disconnected</option>
            <option value="FAILED">Failed</option>
            <option value="TIMED_OUT">Timed Out</option>
          </select>
        </div>
      </div>

      {/* Error state */}
      {error && (
        <div className="p-4 bg-rose-50 border border-rose-200 rounded-xl flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 text-rose-600 flex-shrink-0 mt-0.5" />
          <div className="text-sm">
            <p className="font-semibold text-rose-900">Failed to load call sessions</p>
            <p className="text-rose-700 mt-0.5">{(error as Error).message}</p>
          </div>
        </div>
      )}

      {/* Calls Table */}
      <div className="bg-white border border-slate-200 rounded-xl overflow-hidden shadow-sm">
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-sm">
            <thead>
              <tr className="bg-slate-50/75 border-b border-slate-200 text-xs font-semibold text-slate-500 uppercase tracking-wider">
                <th className="py-3 px-4">Session & Caller</th>
                <th className="py-3 px-4">Status</th>
                <th className="py-3 px-4">Phone Verification</th>
                <th className="py-3 px-4">Duration & Turns</th>
                <th className="py-3 px-4">Avg Latency (STT / LLM / TTS)</th>
                <th className="py-3 px-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {isLoading ? (
                Array.from({ length: 5 }).map((_, i) => (
                  <tr key={i} className="animate-pulse">
                    <td className="py-4 px-4">
                      <div className="h-4 bg-slate-200 rounded w-28 mb-1.5" />
                      <div className="h-3 bg-slate-100 rounded w-20" />
                    </td>
                    <td className="py-4 px-4"><div className="h-5 bg-slate-200 rounded w-16" /></td>
                    <td className="py-4 px-4"><div className="h-5 bg-slate-200 rounded w-24" /></td>
                    <td className="py-4 px-4"><div className="h-4 bg-slate-200 rounded w-20" /></td>
                    <td className="py-4 px-4"><div className="h-4 bg-slate-200 rounded w-32" /></td>
                    <td className="py-4 px-4 text-right"><div className="h-7 bg-slate-200 rounded w-16 ml-auto" /></td>
                  </tr>
                ))
              ) : filteredCalls.length === 0 ? (
                <tr>
                  <td colSpan={6} className="py-12">
                    <EmptyState
                      icon={PhoneCall}
                      title="No voice sessions found"
                      description={
                        searchTerm || statusFilter !== 'ALL'
                          ? 'No call sessions match your filter criteria.'
                          : 'Voice call sessions will appear here once callers connect.'
                      }
                    />
                  </td>
                </tr>
              ) : (
                filteredCalls.map((call) => (
                  <tr key={call.id} className="hover:bg-slate-50/80 transition group">
                    <td className="py-3.5 px-4">
                      <div className="font-medium text-slate-900 flex items-center gap-1.5">
                        <span className="font-mono text-xs text-slate-500">#{call.id.slice(0, 8)}</span>
                      </div>
                      <div className="text-xs text-slate-500 mt-0.5">
                        {call.caller_phone_masked || 'Unknown caller'} • {formatDateTime(call.started_at)}
                      </div>
                    </td>
                    <td className="py-3.5 px-4">
                      <StatusBadge status={call.status as CallSessionStatus} />
                    </td>
                    <td className="py-3.5 px-4">
                      <StatusBadge status={call.phone_verification_status} />
                    </td>
                    <td className="py-3.5 px-4">
                      <div className="text-slate-800 font-medium">
                        {formatDuration(call.duration_seconds)}
                      </div>
                      <div className="text-xs text-slate-500">
                        {call.total_turn_count} turns {call.interruption_count > 0 ? `(${call.interruption_count} int.)` : ''}
                      </div>
                    </td>
                    <td className="py-3.5 px-4 font-mono text-xs text-slate-600">
                      <span className="text-teal-700 font-medium" title="STT TTFB">{call.avg_stt_ttfb_ms ?? '—'}ms</span>
                      <span className="text-slate-300 mx-1">/</span>
                      <span className="text-indigo-700 font-medium" title="LLM TTFB">{call.avg_llm_ttfb_ms ?? '—'}ms</span>
                      <span className="text-slate-300 mx-1">/</span>
                      <span className="text-emerald-700 font-medium" title="TTS TTFB">{call.avg_tts_ttfb_ms ?? '—'}ms</span>
                    </td>
                    <td className="py-3.5 px-4 text-right">
                      <button
                        onClick={() => {
                          setSelectedCallId(call.id);
                          setActiveModalTab('transcript');
                        }}
                        className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium text-teal-700 bg-teal-50 border border-teal-200/60 rounded-md hover:bg-teal-100 transition shadow-sm"
                      >
                        <Eye className="w-3.5 h-3.5" />
                        Inspect
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Inspect Call Detail Modal */}
      <Modal
        isOpen={Boolean(selectedCallId)}
        onClose={() => setSelectedCallId(null)}
        title="Voice Session Audit"
        maxWidth="4xl"
      >
        {isLoadingDetail || !callDetail ? (
          <div className="py-16 text-center text-slate-400 animate-pulse space-y-4">
            <Activity className="w-8 h-8 mx-auto text-teal-600 animate-spin" />
            <p className="text-sm">Loading complete transcript and tool telemetries...</p>
          </div>
        ) : (
          <div className="space-y-6">
            {/* Call Header Summary Card */}
            <div className="bg-slate-50 rounded-xl p-4 border border-slate-200 grid grid-cols-2 sm:grid-cols-4 gap-4">
              <div>
                <p className="text-xs text-slate-500 uppercase font-medium">Session ID</p>
                <p className="font-mono text-xs font-semibold text-slate-800 mt-1 truncate" title={callDetail.id}>
                  {callDetail.id}
                </p>
              </div>
              <div>
                <p className="text-xs text-slate-500 uppercase font-medium">Session Status</p>
                <div className="mt-1">
                  <StatusBadge status={callDetail.status} />
                </div>
              </div>
              <div>
                <p className="text-xs text-slate-500 uppercase font-medium">Caller Phone</p>
                <p className="text-sm font-semibold text-slate-900 mt-1">
                  {callDetail.caller_phone_masked || 'Unknown Phone'}
                </p>
              </div>
              <div>
                <p className="text-xs text-slate-500 uppercase font-medium">Total Duration</p>
                <p className="text-sm font-semibold text-slate-900 mt-1">
                  {formatDuration(callDetail.duration_seconds)}
                </p>
              </div>
            </div>

            {/* Verification & Disconnect Alert */}
            <div className="flex flex-wrap items-center justify-between gap-3 p-3 bg-white border border-slate-200 rounded-lg text-xs">
              <div className="flex items-center gap-2">
                <span className="text-slate-500 font-medium">Verification State:</span>
                <StatusBadge status={callDetail.phone_verification_status} />
                {callDetail.phone_confirmed && (
                  <span className="text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded text-[11px] font-medium border border-emerald-200">
                    Confirmed via Voice Gate
                  </span>
                )}
              </div>
              {callDetail.disconnect_reason && (
                <div className="text-slate-500">
                  <span className="font-medium">Disconnect:</span> <span className="font-mono">{callDetail.disconnect_reason}</span>
                </div>
              )}
            </div>

            {/* Latency Telemetry Grid */}
            <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
              <div className="p-3 bg-teal-50/50 border border-teal-100 rounded-lg text-center">
                <p className="text-[11px] font-medium uppercase text-teal-800">Avg STT TTFB</p>
                <p className="text-lg font-bold font-mono text-teal-900 mt-0.5">
                  {callDetail.avg_stt_ttfb_ms !== null ? `${callDetail.avg_stt_ttfb_ms} ms` : '—'}
                </p>
              </div>
              <div className="p-3 bg-indigo-50/50 border border-indigo-100 rounded-lg text-center">
                <p className="text-[11px] font-medium uppercase text-indigo-800">Avg LLM TTFB</p>
                <p className="text-lg font-bold font-mono text-indigo-900 mt-0.5">
                  {callDetail.avg_llm_ttfb_ms !== null ? `${callDetail.avg_llm_ttfb_ms} ms` : '—'}
                </p>
              </div>
              <div className="p-3 bg-emerald-50/50 border border-emerald-100 rounded-lg text-center">
                <p className="text-[11px] font-medium uppercase text-emerald-800">Avg TTS TTFB</p>
                <p className="text-lg font-bold font-mono text-emerald-900 mt-0.5">
                  {callDetail.avg_tts_ttfb_ms !== null ? `${callDetail.avg_tts_ttfb_ms} ms` : '—'}
                </p>
              </div>
              <div className="p-3 bg-slate-50 border border-slate-200 rounded-lg text-center">
                <p className="text-[11px] font-medium uppercase text-slate-600">Total Turns</p>
                <p className="text-lg font-bold font-mono text-slate-800 mt-0.5">
                  {callDetail.total_turn_count}
                </p>
              </div>
              <div className="p-3 bg-slate-50 border border-slate-200 rounded-lg text-center">
                <p className="text-[11px] font-medium uppercase text-slate-600">Interruptions</p>
                <p className="text-lg font-bold font-mono text-slate-800 mt-0.5">
                  {callDetail.interruption_count}
                </p>
              </div>
            </div>

            {/* Navigation Tabs */}
            <div className="flex border-b border-slate-200 gap-4 text-sm font-medium">
              <button
                onClick={() => setActiveModalTab('transcript')}
                className={`pb-2.5 flex items-center gap-2 border-b-2 transition ${
                  activeModalTab === 'transcript'
                    ? 'border-teal-600 text-teal-700 font-semibold'
                    : 'border-transparent text-slate-500 hover:text-slate-800'
                }`}
              >
                <MessageSquare className="w-4 h-4" />
                Transcript ({callDetail.transcript_turns.length})
              </button>
              <button
                onClick={() => setActiveModalTab('tools')}
                className={`pb-2.5 flex items-center gap-2 border-b-2 transition ${
                  activeModalTab === 'tools'
                    ? 'border-teal-600 text-teal-700 font-semibold'
                    : 'border-transparent text-slate-500 hover:text-slate-800'
                }`}
              >
                <Wrench className="w-4 h-4" />
                Tool Executions ({callDetail.tool_executions.length})
              </button>
            </div>

            {/* Tab 1: Transcript Timeline */}
            {activeModalTab === 'transcript' && (
              <div className="space-y-3 max-h-96 overflow-y-auto pr-1">
                {callDetail.transcript_turns.length === 0 ? (
                  <p className="text-sm text-slate-400 py-6 text-center italic">
                    No transcript turns recorded for this session.
                  </p>
                ) : (
                  callDetail.transcript_turns.map((turn) => {
                    const speakerUpper = String(turn.speaker || '').toUpperCase();
                    const isCaller = speakerUpper === 'CALLER' || speakerUpper === 'USER';
                    const isSystem = speakerUpper === 'SYSTEM';
                    return (
                      <div
                        key={turn.id}
                        className={`p-3.5 rounded-xl border text-sm transition ${
                          isCaller
                            ? 'bg-blue-50/40 border-blue-100 ml-4'
                            : isSystem
                            ? 'bg-amber-50/40 border-amber-100'
                            : 'bg-teal-50/40 border-teal-100 mr-4'
                        }`}
                      >
                        <div className="flex items-center justify-between text-xs text-slate-500 mb-1.5">
                          <span className="font-semibold capitalize flex items-center gap-1.5">
                            {isCaller ? (
                              <span className="text-blue-800 font-bold">Caller</span>
                            ) : isSystem ? (
                              <span className="text-amber-800 font-bold">System</span>
                            ) : (
                              <span className="text-teal-800 font-bold">Doctor Assistant</span>
                            )}
                            <span className="text-[11px] font-normal text-slate-400">
                              turn #{turn.turn_index}
                            </span>
                          </span>

                          <div className="flex items-center gap-2 font-mono text-[11px]">
                            {turn.stt_latency_ms !== null && (
                              <span className="text-blue-700 bg-blue-100/60 px-1.5 py-0.5 rounded">
                                STT: {turn.stt_latency_ms}ms
                              </span>
                            )}
                            {turn.llm_ttfb_ms !== null && (
                              <span className="text-indigo-700 bg-indigo-100/60 px-1.5 py-0.5 rounded">
                                LLM: {turn.llm_ttfb_ms}ms
                              </span>
                            )}
                            {turn.tts_ttfb_ms !== null && (
                              <span className="text-emerald-700 bg-emerald-100/60 px-1.5 py-0.5 rounded">
                                TTS: {turn.tts_ttfb_ms}ms
                              </span>
                            )}
                            {turn.was_interrupted && (
                              <span className="bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded font-sans font-medium text-[10px]">
                                Interrupted
                              </span>
                            )}
                          </div>
                        </div>
                        <p className="text-slate-800 leading-relaxed whitespace-pre-wrap">{turn.text}</p>
                      </div>
                    );
                  })
                )}
              </div>
            )}

            {/* Tab 2: Tool Executions */}
            {activeModalTab === 'tools' && (
              <div className="space-y-3 max-h-96 overflow-y-auto pr-1">
                {callDetail.tool_executions.length === 0 ? (
                  <p className="text-sm text-slate-400 py-6 text-center italic">
                    No tool executions triggered in this session.
                  </p>
                ) : (
                  callDetail.tool_executions.map((tool) => (
                    <div
                      key={tool.id}
                      className="p-4 rounded-xl border border-slate-200 bg-slate-50/60 space-y-3"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex items-center gap-2">
                          <span className="font-mono font-semibold text-xs text-teal-800 bg-teal-50 px-2 py-0.5 rounded border border-teal-200">
                            {tool.tool_name}
                          </span>
                          <StatusBadge status={tool.status} />
                        </div>
                        <div className="text-xs text-slate-500 font-mono">
                          {tool.duration_ms ? `${tool.duration_ms}ms` : '—'} • {formatDateTime(tool.started_at)}
                        </div>
                      </div>

                      {tool.idempotency_key && (
                        <div className="text-xs font-mono text-slate-500">
                          Idempotency Key: <span className="text-slate-700">{tool.idempotency_key}</span>
                        </div>
                      )}

                      {/* Request Summary */}
                      <div>
                        <p className="text-[11px] font-semibold text-slate-500 uppercase mb-1">Arguments</p>
                        <pre className="bg-slate-900 text-slate-100 p-2.5 rounded-lg text-xs font-mono overflow-x-auto max-h-32">
                          {JSON.stringify(tool.request_summary, null, 2)}
                        </pre>
                      </div>

                      {/* Response Summary */}
                      <div>
                        <p className="text-[11px] font-semibold text-slate-500 uppercase mb-1">Result</p>
                        <pre className="bg-slate-900 text-slate-100 p-2.5 rounded-lg text-xs font-mono overflow-x-auto max-h-32">
                          {JSON.stringify(tool.response_summary, null, 2)}
                        </pre>
                      </div>
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
        )}
      </Modal>
    </div>
  );
};
