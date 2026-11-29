import {
  createContext,
  createElement,
  useContext,
  useEffect,
  useRef,
  useState,
  useCallback,
  type ReactNode,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { getEventsWsUrl } from '../lib/env';
import type { RealtimeEventEnvelope } from '../types/api';

export type WsConnectionStatus = 'connecting' | 'connected' | 'disconnected';

export interface CallLiveSnapshot {
  callId: string;
  pcId?: string;
  agentState?: string;
  phoneStatus?: string;
  maskedPhone?: string | null;
  phoneConfirmed?: boolean;
}

interface RealtimeContextValue {
  status: WsConnectionStatus;
  lastEvent: RealtimeEventEnvelope | null;
  eventsFeed: RealtimeEventEnvelope[];
  pcToCallId: Record<string, string>;
  callStatesById: Record<string, CallLiveSnapshot>;
}

const RealtimeContext = createContext<RealtimeContextValue | null>(null);

export function RealtimeEventsProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<WsConnectionStatus>('disconnected');
  const [lastEvent, setLastEvent] = useState<RealtimeEventEnvelope | null>(null);
  const [eventsFeed, setEventsFeed] = useState<RealtimeEventEnvelope[]>([]);
  const [pcToCallId, setPcToCallId] = useState<Record<string, string>>({});
  const [callStatesById, setCallStatesById] = useState<Record<string, CallLiveSnapshot>>({});
  const wsRef = useRef<WebSocket | null>(null);
  const pingIntervalRef = useRef<number | null>(null);
  const reconnectTimeoutRef = useRef<number | null>(null);
  const processedEventIds = useRef<Set<string>>(new Set());

  const handleEvent = useCallback(
    (event: RealtimeEventEnvelope) => {
      if (!event.event_id || processedEventIds.current.has(event.event_id)) {
        return;
      }
      processedEventIds.current.add(event.event_id);
      if (processedEventIds.current.size > 400) {
        const first = processedEventIds.current.values().next().value;
        if (first) processedEventIds.current.delete(first);
      }

      setLastEvent(event);
      setEventsFeed((prev) => [event, ...prev].slice(0, 200));

      const cid = event.call_id;
      if (cid) {
        if (event.event_type === 'CALL_STARTED' && typeof event.data?.pc_id === 'string') {
          const pcIdVal = event.data.pc_id;
          setPcToCallId((prev) => (prev[pcIdVal] === cid ? prev : { ...prev, [pcIdVal]: cid }));
          setCallStatesById((prev) => ({
            ...prev,
            [cid]: {
              ...prev[cid],
              callId: cid,
              pcId: pcIdVal,
              agentState: prev[cid]?.agentState ?? 'LISTENING',
              phoneStatus: prev[cid]?.phoneStatus ?? 'NOT_PROVIDED',
            },
          }));
        } else if (
          event.event_type === 'AGENT_STATE_CHANGED' &&
          typeof event.data?.current_state === 'string'
        ) {
          const nextAgent = event.data.current_state;
          setCallStatesById((prev) => ({
            ...prev,
            [cid]: {
              ...prev[cid],
              callId: cid,
              agentState: nextAgent,
            },
          }));
        } else if (event.event_type === 'PHONE_VERIFICATION_UPDATED') {
          const nextPhoneStatus =
            typeof event.data?.verification_status === 'string'
              ? event.data.verification_status
              : undefined;
          const nextMasked =
            typeof event.data?.caller_phone_masked === 'string'
              ? event.data.caller_phone_masked
              : undefined;
          const nextConfirmed =
            typeof event.data?.phone_confirmed === 'boolean'
              ? event.data.phone_confirmed
              : undefined;
          setCallStatesById((prev) => ({
            ...prev,
            [cid]: {
              ...prev[cid],
              callId: cid,
              ...(nextPhoneStatus ? { phoneStatus: nextPhoneStatus } : {}),
              ...(nextMasked !== undefined ? { maskedPhone: nextMasked } : {}),
              ...(nextConfirmed !== undefined ? { phoneConfirmed: nextConfirmed } : {}),
            },
          }));
        }
      }

      switch (event.event_type) {
        case 'APPOINTMENT_BOOKED':
        case 'APPOINTMENT_CANCELLED':
          queryClient.invalidateQueries({ queryKey: ['appointments'] });
          queryClient.invalidateQueries({ queryKey: ['overview-metrics'] });
          queryClient.invalidateQueries({ queryKey: ['doctors'] });
          break;
        case 'CALL_STARTED':
        case 'CALL_ENDED':
        case 'CALL_STATE_CHANGED':
        case 'AGENT_STATE_CHANGED':
        case 'PHONE_VERIFICATION_UPDATED':
          queryClient.invalidateQueries({ queryKey: ['calls'] });
          queryClient.invalidateQueries({ queryKey: ['overview-metrics'] });
          break;
        case 'TOOL_EXECUTION_STARTED':
        case 'TOOL_EXECUTION_COMPLETED':
        case 'TOOL_EXECUTION_FAILED':
          queryClient.invalidateQueries({ queryKey: ['tool-activity'] });
          queryClient.invalidateQueries({ queryKey: ['calls'] });
          break;
        case 'DOCTOR_AVAILABILITY_UPDATED':
          queryClient.invalidateQueries({ queryKey: ['doctors'] });
          queryClient.invalidateQueries({ queryKey: ['doctor-detail'] });
          break;
        default:
          break;
      }
    },
    [queryClient]
  );

  useEffect(() => {
    let unmounted = false;

    function connect() {
      if (unmounted) return;

      setStatus('connecting');
      const wsUrl = getEventsWsUrl();

      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        if (unmounted) {
          ws.close();
          return;
        }
        setStatus('connected');
        pingIntervalRef.current = window.setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'ping' }));
          }
        }, 15000);
      };

      ws.onmessage = (e) => {
        try {
          const envelope: RealtimeEventEnvelope = JSON.parse(e.data);
          if (envelope && envelope.event_type) {
            handleEvent(envelope);
          }
        } catch {
          // ignore pong / non-JSON frames
        }
      };

      ws.onclose = () => {
        if (unmounted) return;
        setStatus('disconnected');
        if (pingIntervalRef.current) {
          clearInterval(pingIntervalRef.current);
          pingIntervalRef.current = null;
        }
        reconnectTimeoutRef.current = window.setTimeout(() => {
          connect();
        }, 3000);
      };

      ws.onerror = () => {
        ws.close();
      };
    }

    connect();

    return () => {
      unmounted = true;
      if (pingIntervalRef.current) clearInterval(pingIntervalRef.current);
      if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current);
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [handleEvent]);

  return createElement(
    RealtimeContext.Provider,
    { value: { status, lastEvent, eventsFeed, pcToCallId, callStatesById } },
    children,
  );
}

export function useRealtimeEvents(): RealtimeContextValue {
  const ctx = useContext(RealtimeContext);
  return (
    ctx ?? {
      status: 'disconnected',
      lastEvent: null,
      eventsFeed: [],
      pcToCallId: {},
      callStatesById: {},
    }
  );
}
