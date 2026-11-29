import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Mic,
  MicOff,
  PhoneOff,
  Volume2,
  Sparkles,
  AlertTriangle,
  Radio,
  CheckCircle2,
  Cpu,
  ShieldCheck,
} from 'lucide-react';
import { api, ApiClientError } from '../api/client';
import { StatusBadge } from '../components/StatusBadge';
import { useRealtimeEvents } from '../hooks/useRealtimeEvents';
import { cn } from '../lib/utils';

interface TranscriptItem {
  id: string;
  role: 'caller' | 'assistant';
  text: string;
  timestamp: string;
  toolCall?: string;
  interrupted?: boolean;
}

function formatGeminiModelLabel(model?: string): string {
  if (!model) return 'configured Gemini LLM';
  return model
    .split('-')
    .map((part) => (/^\d+(\.\d+)?$/.test(part) ? part : part.charAt(0).toUpperCase() + part.slice(1)))
    .join(' ');
}

function formatElevenLabsModelLabel(model: string | undefined, fallback: string): string {
  if (!model) return fallback;
  const normalized = model.toLowerCase();
  if (normalized === 'scribe_v2_realtime') return 'ElevenLabs Scribe v2 Realtime';
  if (normalized === 'eleven_flash_v2_5') return 'ElevenLabs Flash v2.5';
  if (normalized === 'eleven_turbo_v2_5') return 'ElevenLabs Turbo v2.5';
  if (normalized === 'eleven_multilingual_v2') return 'ElevenLabs Multilingual v2';
  return `ElevenLabs ${model.replace(/_/g, ' ')}`;
}

export function LiveVoicePage() {
  const { eventsFeed, pcToCallId, callStatesById } = useRealtimeEvents();
  const [isCalling, setIsCalling] = useState(false);
  const [isConnecting, setIsConnecting] = useState(false);
  const [isMuted, setIsMuted] = useState(false);
  const [connectionState, setConnectionState] = useState<string>('disconnected');
  const [handshakeMs, setHandshakeMs] = useState<number | null>(null);
  const [candidateCount, setCandidateCount] = useState<number>(0);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [transcripts, setTranscripts] = useState<TranscriptItem[]>([]);
  const [interimCallerText, setInterimCallerText] = useState<string>('');
  const [streamingAssistantText, setStreamingAssistantText] = useState<string>('');
  const [activeToolCall, setActiveToolCall] = useState<string | null>(null);
  const [pcId, setPcId] = useState<string | null>(null);
  const [offerCallId, setOfferCallId] = useState<string | null>(null);

  const pcRef = useRef<RTCPeerConnection | null>(null);
  const dataChannelRef = useRef<RTCDataChannel | null>(null);
  const dcPingRef = useRef<number | null>(null);
  const localStreamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const animFrameRef = useRef<number | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);
  const connectStartMsRef = useRef<number>(0);
  const isMutedRef = useRef<boolean>(false);
  const streamingBotRef = useRef<string>('');
  const lastFinalCallerRef = useRef<string>('');
  const lastCommittedBotRef = useRef<string>('');
  const errorFatalRef = useRef<boolean>(false);

  const {
    data: workerHealth,
    isLoading: workerHealthLoading,
    error: workerHealthError,
  } = useQuery({
    queryKey: ['worker-health'],
    queryFn: () => api.getWorkerHealth(),
    retry: 1,
  });

  const isWorkerReachable = Boolean(workerHealth) && !workerHealthError;
  const isLiveConfigured = isWorkerReachable && Boolean(workerHealth?.live_pipeline_configured);
  const sttModelLabel = formatElevenLabsModelLabel(workerHealth?.stt_model, 'ElevenLabs Scribe v2 Realtime');
  const llmModelLabel = formatGeminiModelLabel(workerHealth?.llm_model);
  const ttsModelLabel = formatElevenLabsModelLabel(workerHealth?.tts_model, 'ElevenLabs Flash v2.5');

  const resolvedCallId = useMemo(() => {
    if (offerCallId) return offerCallId;
    if (pcId && pcToCallId[pcId]) return pcToCallId[pcId];
    if (!pcId) return null;
    for (let i = eventsFeed.length - 1; i >= 0; i -= 1) {
      const ev = eventsFeed[i];
      if (ev.event_type === 'CALL_STARTED' && ev.data?.pc_id === pcId && ev.call_id) {
        return ev.call_id;
      }
    }
    return null;
  }, [offerCallId, pcId, pcToCallId, eventsFeed]);

  // Poll backend call snapshot while calling as a resilient fallback if WS reconnects or drops frames.
  const { data: activeCallDetail } = useQuery({
    queryKey: ['live-call-detail', resolvedCallId],
    queryFn: () =>
      resolvedCallId && typeof api.getCallDetail === 'function'
        ? api.getCallDetail(resolvedCallId)
        : Promise.resolve(null),
    enabled: Boolean(resolvedCallId) && isCalling,
    refetchInterval: 3000,
    retry: 0,
  });

  // Correlate current peer connection with backend call_id + live verification/agent states via WS + REST fallback
  const liveSessionState = useMemo(() => {
    if (!pcId && !resolvedCallId) {
      return {
        callId: null as string | null,
        agentState: 'IDLE',
        phoneStatus: 'NOT_PROVIDED',
        maskedPhone: null as string | null,
      };
    }
    const cached = resolvedCallId ? callStatesById[resolvedCallId] : undefined;
    let agentState = cached?.agentState || activeCallDetail?.agent_state || 'LISTENING';
    let phoneStatus =
      cached?.phoneStatus || activeCallDetail?.phone_verification_status || 'NOT_PROVIDED';
    let maskedPhone: string | null =
      cached?.maskedPhone ?? activeCallDetail?.caller_phone_masked ?? null;

    if (resolvedCallId && !cached) {
      for (let i = eventsFeed.length - 1; i >= 0; i -= 1) {
        const ev = eventsFeed[i];
        if (ev.call_id !== resolvedCallId) continue;
        if (ev.event_type === 'AGENT_STATE_CHANGED' && typeof ev.data?.current_state === 'string') {
          agentState = ev.data.current_state;
        }
        if (ev.event_type === 'PHONE_VERIFICATION_UPDATED') {
          if (typeof ev.data?.verification_status === 'string') {
            phoneStatus = ev.data.verification_status;
          }
          if (typeof ev.data?.caller_phone_masked === 'string') {
            maskedPhone = ev.data.caller_phone_masked;
          }
        }
      }
    }
    return { callId: resolvedCallId, agentState, phoneStatus, maskedPhone };
  }, [pcId, resolvedCallId, callStatesById, activeCallDetail, eventsFeed]);

  const addTranscript = useCallback(
    (role: 'caller' | 'assistant', text: string, opts?: { toolCall?: string; interrupted?: boolean }) => {
      const cleaned = text.trim();
      if (!cleaned) return;
      setTranscripts((prev) => [
        ...prev,
        {
          id: Math.random().toString(36).substring(2, 10),
          role,
          text: cleaned,
          timestamp: new Date().toLocaleTimeString(),
          toolCall: opts?.toolCall,
          interrupted: opts?.interrupted,
        },
      ]);
    },
    []
  );

  const startVisualizer = useCallback((stream: MediaStream) => {
    try {
      const AudioContextClass =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const audioCtx = new AudioContextClass();
      audioCtxRef.current = audioCtx;
      const analyser = audioCtx.createAnalyser();
      analyser.fftSize = 64;
      const source = audioCtx.createMediaStreamSource(stream);
      source.connect(analyser);

      const bufferLength = analyser.frequencyBinCount;
      const dataArray = new Uint8Array(bufferLength);
      const canvas = canvasRef.current;
      if (!canvas) return;
      const canvasCtx = canvas.getContext('2d');
      if (!canvasCtx) return;

      const draw = () => {
        animFrameRef.current = requestAnimationFrame(draw);
        analyser.getByteFrequencyData(dataArray);

        canvasCtx.fillStyle = '#0f172a';
        canvasCtx.fillRect(0, 0, canvas.width, canvas.height);

        const barWidth = (canvas.width / bufferLength) * 2;
        let x = 0;

        for (let i = 0; i < bufferLength; i++) {
          const barHeight = (dataArray[i] / 255) * canvas.height;
          canvasCtx.fillStyle = isMutedRef.current ? '#64748b' : '#0d9488';
          canvasCtx.fillRect(x, canvas.height - barHeight, barWidth - 1, barHeight);
          x += barWidth;
        }
      };
      draw();
    } catch {
      // ignore audio context failures in unsupported environments
    }
  }, []);

  const stopCall = useCallback(async () => {
    if (dcPingRef.current) {
      clearInterval(dcPingRef.current);
      dcPingRef.current = null;
    }
    if (dataChannelRef.current) {
      if (dataChannelRef.current.readyState === 'open') {
        try {
          dataChannelRef.current.send(
            JSON.stringify({
              label: 'rtvi-ai',
              type: 'disconnect-bot',
              id: `disc-${Date.now()}`,
            })
          );
        } catch {
          // ignore send errors during teardown
        }
      }
      dataChannelRef.current.close();
      dataChannelRef.current = null;
    }
    if (animFrameRef.current) {
      cancelAnimationFrame(animFrameRef.current);
      animFrameRef.current = null;
    }
    if (audioCtxRef.current) {
      audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    if (localStreamRef.current) {
      localStreamRef.current.getTracks().forEach((track) => track.stop());
      localStreamRef.current = null;
    }
    if (pcRef.current) {
      pcRef.current.close();
      pcRef.current = null;
    }
    streamingBotRef.current = '';
    setStreamingAssistantText('');
    setInterimCallerText('');
    setActiveToolCall(null);
    setIsCalling(false);
    setIsConnecting(false);
    setIsMuted(false);
    isMutedRef.current = false;
    errorFatalRef.current = false;
    setOfferCallId(null);
    setConnectionState('disconnected');
  }, []);

  const handleRtviMessage = useCallback(
    (rawData: string) => {
      try {
        const msg = JSON.parse(rawData);
        if (!msg || typeof msg.type !== 'string') return;
        const payload = msg.data || {};

        switch (msg.type) {
          case 'user-transcription':
          case 'user-input': {
            const text = typeof payload.text === 'string' ? payload.text.trim() : '';
            if (!text) break;
            if (payload.final) {
              setInterimCallerText('');
              if (lastFinalCallerRef.current !== text) {
                lastFinalCallerRef.current = text;
                addTranscript('caller', text);
              }
            } else {
              setInterimCallerText(text);
            }
            break;
          }
          case 'bot-llm-started': {
            streamingBotRef.current = '';
            lastCommittedBotRef.current = '';
            setStreamingAssistantText('');
            break;
          }
          case 'bot-llm-text': {
            if (typeof payload.text === 'string') {
              if (!errorFatalRef.current) {
                setErrorMessage(null);
              }
              streamingBotRef.current += payload.text;
              setStreamingAssistantText(streamingBotRef.current);
            }
            break;
          }
          case 'bot-llm-stopped': {
            const assembled = streamingBotRef.current.trim();
            if (assembled) {
              lastCommittedBotRef.current = assembled;
              addTranscript('assistant', assembled);
            }
            streamingBotRef.current = '';
            setStreamingAssistantText('');
            break;
          }
          case 'bot-output':
          case 'bot-tts-text':
          case 'bot-transcription': {
            const text = typeof payload.text === 'string' ? payload.text.trim() : '';
            if (!text) break;
            if (!errorFatalRef.current) {
              setErrorMessage(null);
            }
            if (msg.type === 'bot-output' && payload.spoken_status && payload.spoken_status !== 'completed') {
              break;
            }
            // Commit standalone spoken TTS prompts (like idle check-ins) not already captured via LLM stream
            if (!streamingBotRef.current && !lastCommittedBotRef.current.includes(text)) {
              lastCommittedBotRef.current = text;
              addTranscript('assistant', text);
            }
            break;
          }
          case 'bot-interrupted': {
            const partial = streamingBotRef.current.trim();
            if (partial) {
              addTranscript('assistant', partial, { interrupted: true });
            }
            streamingBotRef.current = '';
            setStreamingAssistantText('');
            break;
          }
          case 'llm-function-call-started':
          case 'llm-function-call-in-progress': {
            const fnName =
              typeof payload.function_name === 'string' && payload.function_name
                ? payload.function_name
                : 'backend_tool';
            setActiveToolCall(fnName);
            break;
          }
          case 'llm-function-call-stopped': {
            if (activeToolCall) {
              addTranscript('assistant', `Executed ${activeToolCall.replace(/_/g, ' ')}`, {
                toolCall: activeToolCall,
              });
            }
            setActiveToolCall(null);
            break;
          }
          case 'error':
          case 'error-response': {
            if (typeof payload.error === 'string' && payload.error) {
              errorFatalRef.current = payload.fatal === true;
              setErrorMessage(payload.error);
            }
            break;
          }
          default:
            break;
        }
      } catch {
        // ignore non-JSON keepalives
      }
    },
    [activeToolCall, addTranscript]
  );

  const attachDataChannel = useCallback(
    (dc: RTCDataChannel) => {
      dataChannelRef.current = dc;
      const onOpen = () => {
        try {
          dc.send(
            JSON.stringify({
              label: 'rtvi-ai',
              type: 'client-ready',
              id: `ready-${Date.now()}`,
              data: {
                version: '2.4.0',
                about: {
                  library: 'medicall-web',
                  library_version: '1.0.0',
                  platform: 'browser',
                },
              },
            })
          );
        } catch {
          // ignore send errors
        }
        if (dcPingRef.current) clearInterval(dcPingRef.current);
        dcPingRef.current = window.setInterval(() => {
          if (dc.readyState === 'open') {
            dc.send(`ping:${Date.now()}`);
          }
        }, 1000);
      };

      if (dc.readyState === 'open') {
        onOpen();
      } else {
        dc.onopen = onOpen;
      }

      dc.onmessage = (msgEvent) => {
        if (typeof msgEvent.data === 'string') {
          handleRtviMessage(msgEvent.data);
        }
      };

      dc.onclose = () => {
        if (dcPingRef.current) {
          clearInterval(dcPingRef.current);
          dcPingRef.current = null;
        }
      };
    },
    [handleRtviMessage]
  );

  const startCall = async () => {
    errorFatalRef.current = false;
    setErrorMessage(null);
    setTranscripts([]);
    setIsConnecting(true);
    setCandidateCount(0);
    connectStartMsRef.current = performance.now();

    try {
      // 1. Microphone capture
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          sampleRate: 16000,
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      localStreamRef.current = stream;
      startVisualizer(stream);

      // 2. PeerConnection with STUN
      const pc = new RTCPeerConnection({
        iceServers: [{ urls: 'stun:stun.l.google.com:19302' }],
      });
      pcRef.current = pc;

      // Browser offerer creates DataChannel so Pipecat SmallWebRTCConnection receives it
      const dc = pc.createDataChannel('chat', { ordered: true });
      attachDataChannel(dc);

      pc.ondatachannel = (event) => {
        attachDataChannel(event.channel);
      };

      pc.onconnectionstatechange = () => {
        setConnectionState(pc.connectionState);
        if (pc.connectionState === 'connected') {
          setHandshakeMs(Math.round(performance.now() - connectStartMsRef.current));
          setIsConnecting(false);
          setIsCalling(true);
        } else if (pc.connectionState === 'disconnected' || pc.connectionState === 'failed') {
          stopCall();
        }
      };

      pc.ontrack = (event) => {
        if (remoteAudioRef.current && event.streams && event.streams[0]) {
          remoteAudioRef.current.srcObject = event.streams[0];
          remoteAudioRef.current.play().catch(() => {});
        }
      };

      // Add mic tracks
      stream.getAudioTracks().forEach((track) => pc.addTrack(track, stream));

      // Trickle ICE with candidate buffering until /webrtc/offer returns pc_id
      let assignedPcId = '';
      const pendingCandidates: Array<{
        candidate: string;
        sdpMid: string;
        sdpMLineIndex: number;
      }> = [];

      const flushIceCandidates = async (targetPcId: string) => {
        if (pendingCandidates.length === 0) return;
        const batch = pendingCandidates.splice(0, pendingCandidates.length);
        try {
          await api.patchWebRtcIce({ pc_id: targetPcId, candidates: batch });
        } catch {
          // ignore transient patch failure
        }
      };

      pc.onicecandidate = async (event) => {
        if (!event.candidate) return;
        setCandidateCount((prev) => prev + 1);
        const formatted = {
          candidate: event.candidate.candidate,
          sdpMid: event.candidate.sdpMid || '0',
          sdpMLineIndex: event.candidate.sdpMLineIndex || 0,
        };
        if (assignedPcId) {
          try {
            await api.patchWebRtcIce({ pc_id: assignedPcId, candidates: [formatted] });
          } catch {
            // ignore transient patch failure
          }
        } else {
          pendingCandidates.push(formatted);
        }
      };

      // Generate SDP offer
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      await new Promise<void>((resolve) => {
        if (pc.iceGatheringState === 'complete') return resolve();
        const check = () => {
          if (pc.iceGatheringState === 'complete') {
            pc.removeEventListener('icegatheringstatechange', check);
            resolve();
          }
        };
        pc.addEventListener('icegatheringstatechange', check);
        setTimeout(resolve, 800);
      });

      // Exchange SDP offer/answer with voice worker through typed API client
      const sdpPayload = pc.localDescription?.sdp || '';
      const sdpType = pc.localDescription?.type || 'offer';
      let answer: { sdp: string; type: RTCSdpType; pc_id: string; call_id?: string };
      try {
        answer = await api.postWebRtcOffer({ sdp: sdpPayload, type: sdpType });
      } catch (offerErr) {
        if (
          offerErr instanceof ApiClientError &&
          offerErr.status === 503 &&
          (offerErr.code === 'CONFIGURATION_ERROR' || offerErr.code === 'CONFIG_MISSING')
        ) {
          throw new Error(
            `Live provider keys are missing in worker: ${offerErr.missingConfig?.join(', ') || 'ELEVENLABS_API_KEY, GEMINI_API_KEY'}. Configure worker environment variables to activate live streaming.`
          );
        }
        throw offerErr;
      }

      assignedPcId = answer.pc_id;
      setPcId(assignedPcId);
      setOfferCallId(typeof answer.call_id === 'string' && answer.call_id ? answer.call_id : null);
      await flushIceCandidates(assignedPcId);

      await pc.setRemoteDescription(
        new RTCSessionDescription({
          sdp: answer.sdp,
          type: answer.type,
        })
      );
    } catch (err: unknown) {
      stopCall();
      const msg = err instanceof Error ? err.message : String(err);
      setErrorMessage(msg);
    }
  };

  const toggleMute = () => {
    if (localStreamRef.current) {
      localStreamRef.current.getAudioTracks().forEach((track) => {
        track.enabled = !track.enabled;
      });
      const next = !isMuted;
      isMutedRef.current = next;
      setIsMuted(next);
    }
  };

  useEffect(() => {
    return () => {
      stopCall();
    };
  }, [stopCall]);

  return (
    <div className="space-y-6">
      {/* Title & Status */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">Live Voice Reception Assistant</h1>
          <p className="text-xs text-slate-500 mt-1">
            Real-time WebRTC audio connection to MediCall AI voice worker and Pipecat pipeline.
          </p>
        </div>

        <div>
          {workerHealthLoading ? (
            <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg bg-slate-100 border border-slate-200 text-slate-600 text-xs font-medium">
              <Radio className="w-4 h-4 text-slate-400 shrink-0 animate-pulse" />
              <span>Checking Voice Worker...</span>
            </div>
          ) : workerHealthError || !workerHealth ? (
            <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg bg-rose-50 border border-rose-200 text-rose-800 text-xs font-medium">
              <AlertTriangle className="w-4 h-4 text-rose-600 shrink-0" />
              <span>Voice Worker Unavailable</span>
            </div>
          ) : !isLiveConfigured ? (
            <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-800 text-xs font-medium">
              <AlertTriangle className="w-4 h-4 text-amber-600 shrink-0" />
              <span>Provider Sandbox: Missing Live API Keys</span>
            </div>
          ) : (
            <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs font-medium">
              <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0" />
              <span>ElevenLabs + Gemini Live Ready</span>
            </div>
          )}
        </div>
      </div>

      {/* Worker Unreachable Diagnostic Banner */}
      {workerHealthError && !errorMessage && (
        <div className="p-4 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 text-xs flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 text-amber-600 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p className="font-semibold">Voice Worker Connection Issue</p>
            <p className="mt-0.5">{(workerHealthError as Error).message}</p>
          </div>
        </div>
      )}

      {/* Error Banner */}
      {errorMessage && (
        <div className="p-4 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 text-rose-600 shrink-0 mt-0.5" />
          <div className="flex-1">
            <p className="font-semibold">Voice Session Notice</p>
            <p className="mt-0.5">{errorMessage}</p>
          </div>
        </div>
      )}

      {/* Main Console Layout */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left Column: Control Panel & Audio Visualizer */}
        <div className="space-y-6">
          <div className="bg-white border border-slate-200 rounded-xl p-5 shadow-2xs space-y-5">
            <h2 className="text-sm font-semibold text-slate-900 flex items-center gap-2">
              <Radio className="w-4 h-4 text-teal-600" />
              Voice Session Console
            </h2>

            {/* Audio Waveform Canvas */}
            <div className="relative rounded-lg overflow-hidden bg-slate-900 p-2 h-24 flex items-center justify-center">
              <canvas ref={canvasRef} width={280} height={80} className="w-full h-full block" />
              {!isCalling && (
                <div className="absolute inset-0 flex items-center justify-center bg-slate-900/80 backdrop-blur-2xs text-slate-400 text-xs">
                  Microphone idle
                </div>
              )}
            </div>

            {/* Action Buttons */}
            <div className="flex items-center gap-3">
              {!isCalling ? (
                <button
                  onClick={startCall}
                  disabled={isConnecting}
                  className="flex-1 inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg text-xs font-semibold text-white bg-teal-600 hover:bg-teal-700 disabled:opacity-50 transition-colors shadow-2xs"
                >
                  <Mic className="w-4 h-4" />
                  {isConnecting ? 'Connecting...' : 'Start Voice Call'}
                </button>
              ) : (
                <>
                  <button
                    onClick={toggleMute}
                    aria-label={isMuted ? 'Unmute microphone' : 'Mute microphone'}
                    className={cn(
                      'px-3.5 py-2.5 rounded-lg text-xs font-medium border transition-colors',
                      isMuted
                        ? 'bg-amber-50 text-amber-700 border-amber-200'
                        : 'bg-white text-slate-700 border-slate-200 hover:bg-slate-50'
                    )}
                  >
                    {isMuted ? <MicOff className="w-4 h-4" /> : <Mic className="w-4 h-4" />}
                  </button>
                  <button
                    onClick={stopCall}
                    className="flex-1 inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg text-xs font-semibold text-white bg-rose-600 hover:bg-rose-700 transition-colors shadow-2xs"
                  >
                    <PhoneOff className="w-4 h-4" />
                    End Call
                  </button>
                </>
              )}
            </div>

            {/* Session Telemetry */}
            <div className="pt-4 border-t border-slate-100 space-y-2 text-xs">
              <div className="flex justify-between items-center text-slate-500">
                <span>WebRTC State:</span>
                <span className="font-semibold text-slate-900 capitalize">{connectionState}</span>
              </div>
              <div className="flex justify-between items-center text-slate-500">
                <span>Assistant State:</span>
                <StatusBadge status={isCalling ? liveSessionState.agentState : 'IDLE'} size="sm" />
              </div>
              <div className="flex justify-between items-center text-slate-500">
                <span className="inline-flex items-center gap-1">
                  <ShieldCheck className="w-3.5 h-3.5 text-teal-600" />
                  Phone Gate:
                </span>
                <StatusBadge status={liveSessionState.phoneStatus} size="sm" />
              </div>
              {liveSessionState.maskedPhone && (
                <div className="flex justify-between text-slate-500">
                  <span>Verified Number:</span>
                  <span className="font-mono font-semibold text-slate-900">{liveSessionState.maskedPhone}</span>
                </div>
              )}
              <div className="flex justify-between text-slate-500">
                <span>Handshake Latency:</span>
                <span className="font-semibold text-slate-900">{handshakeMs ? `${handshakeMs}ms` : '—'}</span>
              </div>
              <div className="flex justify-between text-slate-500">
                <span>ICE Candidates:</span>
                <span className="font-semibold text-slate-900">{candidateCount}</span>
              </div>
              <div className="flex justify-between text-slate-500">
                <span>Peer Connection ID:</span>
                <span className="font-mono text-[11px] text-slate-600 truncate max-w-[120px]">{pcId || '—'}</span>
              </div>
            </div>
          </div>

          <div className="bg-slate-50 border border-slate-200 rounded-xl p-4 text-xs text-slate-600 space-y-2">
            <div className="font-semibold text-slate-900 flex items-center gap-1.5">
              <Cpu className="w-4 h-4 text-teal-600" />
              Pipecat 1.17 Pipeline
            </div>
            <p className="text-[11px] text-slate-500 leading-relaxed">
              Inbound voice flows via SmallWebRTC + RTVI v2 DataChannel, transcribed with {sttModelLabel},
              reasoned by {llmModelLabel} with function calling, and synthesized via {ttsModelLabel}.
            </p>
          </div>
        </div>

        {/* Right Column: Real-time Conversation Transcript */}
        <div className="lg:col-span-2 bg-white border border-slate-200 rounded-xl shadow-2xs flex flex-col h-[520px] overflow-hidden">
          <div className="p-4 border-b border-slate-100 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Volume2 className="w-4 h-4 text-teal-600" />
              <h2 className="text-sm font-semibold text-slate-900">Live Conversation Transcript</h2>
              {activeToolCall && (
                <span className="ml-2 px-2 py-0.5 rounded bg-teal-50 border border-teal-200 text-teal-700 text-[11px] font-mono animate-pulse">
                  Running {activeToolCall}...
                </span>
              )}
            </div>
            <span className="text-xs text-slate-400">
              {transcripts.length} {transcripts.length === 1 ? 'turn' : 'turns'}
            </span>
          </div>

          <div className="flex-1 p-5 overflow-y-auto space-y-4">
            {transcripts.length === 0 && !interimCallerText && !streamingAssistantText ? (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 text-slate-400">
                <Sparkles className="w-8 h-8 text-slate-300 mb-2" />
                <p className="text-sm font-medium text-slate-600">No active conversation</p>
                <p className="text-xs text-slate-400 mt-1 max-w-sm">
                  Click <strong>Start Voice Call</strong> to connect audio with the MediCall AI clinic assistant.
                </p>
              </div>
            ) : (
              <>
                {transcripts.map((item) => (
                  <div
                    key={item.id}
                    className={cn('flex flex-col', item.role === 'caller' ? 'items-end' : 'items-start')}
                  >
                    <div className="flex items-center gap-2 mb-1 text-[11px] text-slate-400">
                      <span className="font-semibold capitalize text-slate-600">
                        {item.role === 'caller' ? 'Caller' : 'Doctor Assistant'}
                      </span>
                      <span>{item.timestamp}</span>
                      {item.interrupted && (
                        <span className="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-medium">
                          Interrupted
                        </span>
                      )}
                    </div>

                    {item.toolCall && (
                      <div className="mb-1.5 px-2.5 py-1 rounded bg-teal-50 border border-teal-200 text-teal-800 text-[11px] font-mono inline-flex items-center gap-1.5">
                        <Sparkles className="w-3 h-3 text-teal-600" />
                        Tool: {item.toolCall}
                      </div>
                    )}

                    <div
                      className={cn(
                        'px-4 py-2.5 rounded-2xl max-w-md text-xs leading-relaxed',
                        item.role === 'caller'
                          ? 'bg-teal-600 text-white rounded-br-xs'
                          : 'bg-slate-100 text-slate-800 rounded-bl-xs'
                      )}
                    >
                      {item.text}
                    </div>
                  </div>
                ))}

                {interimCallerText && (
                  <div className="flex flex-col items-end opacity-75">
                    <span className="text-[11px] text-slate-400 mb-1">Caller (listening...)</span>
                    <div className="px-4 py-2 rounded-2xl max-w-md text-xs bg-teal-50 text-teal-900 border border-teal-200 italic">
                      {interimCallerText}
                    </div>
                  </div>
                )}

                {streamingAssistantText && (
                  <div className="flex flex-col items-start opacity-85">
                    <span className="text-[11px] text-slate-400 mb-1">Doctor Assistant (speaking...)</span>
                    <div className="px-4 py-2 rounded-2xl max-w-md text-xs bg-slate-100 text-slate-700 border border-slate-200">
                      {streamingAssistantText}
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </div>

      {/* Hidden Audio element for WebRTC playback */}
      <audio ref={remoteAudioRef} autoPlay playsInline style={{ display: 'none' }} />
    </div>
  );
}
