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

interface RealtimeContextValue {
  status: WsConnectionStatus;
  lastEvent: RealtimeEventEnvelope | null;
  eventsFeed: RealtimeEventEnvelope[];
}

const RealtimeContext = createContext<RealtimeContextValue | null>(null);

export function RealtimeEventsProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<WsConnectionStatus>('disconnected');
  const [lastEvent, setLastEvent] = useState<RealtimeEventEnvelope | null>(null);
  const [eventsFeed, setEventsFeed] = useState<RealtimeEventEnvelope[]>([]);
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
      if (processedEventIds.current.size > 200) {
        const first = processedEventIds.current.values().next().value;
        if (first) processedEventIds.current.delete(first);
      }

      setLastEvent(event);
      setEventsFeed((prev) => [event, ...prev].slice(0, 50));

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
    { value: { status, lastEvent, eventsFeed } },
    children,
  );
}

export function useRealtimeEvents(): RealtimeContextValue {
  const ctx = useContext(RealtimeContext);
  return ctx ?? { status: 'disconnected', lastEvent: null, eventsFeed: [] };
}
