export type AppointmentStatus = 'CONFIRMED' | 'CANCELLED' | 'COMPLETED' | 'NO_SHOW';

export type SlotStatus = 'AVAILABLE' | 'BOOKED' | 'BLOCKED';

export type CallSessionStatus =
  | 'INITIALIZING'
  | 'CONNECTING'
  | 'ACTIVE'
  | 'ENDING'
  | 'DISCONNECTED'
  | 'COMPLETED'
  | 'FAILED'
  | 'TIMED_OUT';

export type AgentState =
  | 'IDLE'
  | 'LISTENING'
  | 'PROCESSING'
  | 'EXECUTING_TOOL'
  | 'SPEAKING';

export type PhoneVerificationState =
  | 'NOT_PROVIDED'
  | 'AWAITING_REPETITION'
  | 'AWAITING_CALLER_CONFIRMATION'
  | 'VERIFIED'
  | 'REJECTED';

export type ToolExecutionStatus = 'STARTED' | 'SUCCEEDED' | 'FAILED' | 'REJECTED';

export interface PaginationMeta {
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface DoctorSummary {
  id: string;
  slug: string;
  full_name: string;
  specialty: string;
  clinic_room: string;
  timezone: string;
  slot_duration_minutes: number;
  is_active: boolean;
}

export interface AvailableSlotDTO {
  slot_id: string;
  doctor_id: string;
  doctor_name: string;
  specialty: string;
  clinic_room: string;
  timezone: string;
  start_at_utc: string;
  end_at_utc: string;
  start_at_local: string;
  end_at_local: string;
  status: SlotStatus;
}

export interface DoctorDetailResponse extends DoctorSummary {
  bio: string;
  created_at: string;
  updated_at: string;
  upcoming_available_slots: AvailableSlotDTO[];
}

export interface DoctorListResponse {
  items: DoctorSummary[];
  pagination: PaginationMeta;
}

export interface AppointmentDTO {
  id: string;
  confirmation_code: string;
  status: AppointmentStatus;
  doctor_id: string;
  doctor_name: string;
  specialty: string;
  clinic_room: string;
  slot_id: string;
  start_at_utc: string;
  end_at_utc: string;
  start_at_local: string;
  end_at_local: string;
  caller_phone_masked: string;
  patient_name: string | null;
  reason_for_visit: string | null;
  booked_via_call_id: string | null;
  cancelled_via_call_id: string | null;
  cancellation_reason: string | null;
  cancelled_at: string | null;
  created_at: string;
}

export interface AppointmentListResponse {
  items: AppointmentDTO[];
  pagination: PaginationMeta;
}

export interface TranscriptTurnDTO {
  id: string;
  call_session_id: string;
  turn_index: number;
  speaker: 'CALLER' | 'AGENT' | 'SYSTEM';
  text: string;
  is_final: boolean;
  was_interrupted: boolean;
  stt_latency_ms: number | null;
  llm_ttfb_ms: number | null;
  tts_ttfb_ms: number | null;
  created_at: string;
  updated_at: string;
}

export interface ToolExecutionDTO {
  id: string;
  call_session_id: string | null;
  tool_call_id: string;
  tool_name: string;
  idempotency_key: string | null;
  request_summary: Record<string, unknown>;
  response_summary: Record<string, unknown>;
  status: ToolExecutionStatus;
  error_code: string | null;
  started_at: string;
  completed_at: string | null;
  duration_ms: number | null;
}

export interface ToolExecutionListResponse {
  items: ToolExecutionDTO[];
  pagination: PaginationMeta;
}

export interface CallSummaryDTO {
  id: string;
  pc_id: string | null;
  status: CallSessionStatus;
  agent_state: AgentState;
  caller_phone_masked: string | null;
  phone_verification_status: PhoneVerificationState;
  phone_confirmed: boolean;
  phone_confirmed_at: string | null;
  started_at: string;
  ended_at: string | null;
  duration_seconds: number | null;
  disconnect_reason: string | null;
  avg_stt_ttfb_ms: number | null;
  avg_llm_ttfb_ms: number | null;
  avg_tts_ttfb_ms: number | null;
  total_turn_count: number;
  interruption_count: number;
  summary_text: string | null;
  created_at: string;
  updated_at: string;
}

export interface CallDetailResponse extends CallSummaryDTO {
  transcript_turns: TranscriptTurnDTO[];
  tool_executions: ToolExecutionDTO[];
}

export interface CallListResponse {
  items: CallSummaryDTO[];
  pagination: PaginationMeta;
}

export interface OverviewMetricsResponse {
  total_appointments: number;
  confirmed_appointments: number;
  cancelled_appointments: number;
  todays_appointments: number;
  active_calls: number;
  completed_calls: number;
  failed_calls: number;
  generated_at_utc: string;
}

export type RealtimeEventType =
  | 'CALL_STARTED'
  | 'CALL_ENDED'
  | 'CALL_STATE_CHANGED'
  | 'AGENT_STATE_CHANGED'
  | 'TRANSCRIPT_UPDATED'
  | 'TOOL_EXECUTION_STARTED'
  | 'TOOL_EXECUTION_COMPLETED'
  | 'TOOL_EXECUTION_FAILED'
  | 'PHONE_VERIFICATION_UPDATED'
  | 'APPOINTMENT_BOOKED'
  | 'APPOINTMENT_CANCELLED'
  | 'DOCTOR_AVAILABILITY_UPDATED'
  | 'SYSTEM_STATUS_UPDATED'
  | 'HEARTBEAT';

export interface RealtimeEventEnvelope {
  event_id: string;
  event_type: RealtimeEventType;
  timestamp: string;
  call_id: string | null;
  data: Record<string, unknown>;
}

export interface WorkerHealthResponse {
  status: string;
  service: string;
  version: string;
  timestamp_utc: string;
  active_sessions: number;
  max_concurrent_sessions: number;
  webrtc_connection_mode: string;
  live_pipeline_configured: boolean;
  missing_config: string[];
  llm_model?: string;
  stt_model?: string;
  tts_model?: string;
}
