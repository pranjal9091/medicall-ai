import type {
  AppointmentDTO,
  AppointmentListResponse,
  CallDetailResponse,
  CallListResponse,
  DoctorDetailResponse,
  DoctorListResponse,
  OverviewMetricsResponse,
  ToolExecutionListResponse,
  WorkerHealthResponse,
} from '../types/api';
import { getApiBaseUrl, getBackendRoutingHint, getVoiceWorkerBaseUrl, isNgrokUrl } from '../lib/env';

const API_BASE = getApiBaseUrl();
const VOICE_BASE = getVoiceWorkerBaseUrl();
const ADMIN_TOKEN_STORAGE_KEY = 'medicall_admin_token';

export class ApiClientError extends Error {
  status?: number;
  code?: string;
  missingConfig?: string[];
  isHtmlResponse?: boolean;

  constructor(
    message: string,
    opts?: {
      status?: number;
      code?: string;
      missingConfig?: string[];
      isHtmlResponse?: boolean;
    }
  ) {
    super(message);
    this.name = 'ApiClientError';
    this.status = opts?.status;
    this.code = opts?.code;
    this.missingConfig = opts?.missingConfig;
    this.isHtmlResponse = opts?.isHtmlResponse;
  }
}

export function getAdminSessionToken(): string | null {
  try {
    return window.sessionStorage.getItem(ADMIN_TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setAdminSessionToken(token: string | null): void {
  try {
    if (token && token.trim()) {
      window.sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, token.trim());
    } else {
      window.sessionStorage.removeItem(ADMIN_TOKEN_STORAGE_KEY);
    }
  } catch {
    // ignore storage restriction
  }
}

export async function parseJsonResponse<T>(resp: Response, endpointLabel: string): Promise<T> {
  const contentType = (resp.headers.get('content-type') || '').toLowerCase();
  const rawText = await resp.text();
  const trimmed = rawText.trimStart().toLowerCase();
  const looksLikeHtml =
    contentType.includes('text/html') ||
    trimmed.startsWith('<!doctype') ||
    trimmed.startsWith('<html') ||
    trimmed.startsWith('you are about to visit');

  if (looksLikeHtml) {
    throw new ApiClientError(
      `${endpointLabel} returned HTML (HTTP ${resp.status}) instead of JSON. ${getBackendRoutingHint()}`,
      {
        status: resp.status,
        code: 'HTML_INSTEAD_OF_JSON',
        isHtmlResponse: true,
      }
    );
  }

  let parsed: unknown = null;
  if (rawText.trim()) {
    try {
      parsed = JSON.parse(rawText);
    } catch {
      if (!resp.ok) {
        throw new ApiClientError(
          `${endpointLabel} failed with HTTP ${resp.status}. ${getBackendRoutingHint()}`,
          { status: resp.status }
        );
      }
      throw new ApiClientError(
        `${endpointLabel} returned invalid non-JSON payload (HTTP ${resp.status}).`,
        { status: resp.status }
      );
    }
  }

  if (!resp.ok) {
    const errObj = parsed as {
      error?: { message?: string; code?: string; missing_config?: string[] };
      detail?: unknown;
    } | null;
    const message =
      errObj?.error?.message ||
      (typeof errObj?.detail === 'string'
        ? errObj.detail
        : errObj?.detail
          ? JSON.stringify(errObj.detail)
          : `${endpointLabel} failed with HTTP ${resp.status}`);
    throw new ApiClientError(message, {
      status: resp.status,
      code: errObj?.error?.code,
      missingConfig: errObj?.error?.missing_config,
    });
  }

  if (parsed === null) {
    throw new ApiClientError(`${endpointLabel} returned an empty response body.`, {
      status: resp.status,
    });
  }

  return parsed as T;
}

async function fetchJson<T>(url: string, endpointLabel: string, options?: RequestInit): Promise<T> {
  const adminToken = getAdminSessionToken();
  const tunnelHeaders: Record<string, string> = isNgrokUrl(url)
    ? { 'ngrok-skip-browser-warning': '1' }
    : {};
  let resp: Response;
  try {
    resp = await fetch(url, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...tunnelHeaders,
        ...(adminToken ? { 'X-Admin-Token': adminToken } : {}),
        ...options?.headers,
      },
    });
  } catch (err) {
    const detail = err instanceof Error ? err.message : String(err);
    throw new ApiClientError(`${endpointLabel} unreachable (${detail}). ${getBackendRoutingHint()}`);
  }

  return parseJsonResponse<T>(resp, endpointLabel);
}

export const api = {
  // Backend & Voice Worker Health
  async getApiHealth(): Promise<{ status: string; service: string }> {
    return fetchJson<{ status: string; service: string }>(
      `${API_BASE}/api/v1/health`,
      'Backend API health'
    );
  },

  // Overview KPIs
  async getOverviewMetrics(): Promise<OverviewMetricsResponse> {
    return fetchJson<OverviewMetricsResponse>(
      `${API_BASE}/api/v1/overview/metrics`,
      'Overview metrics'
    );
  },

  async getToolActivity(limit = 10): Promise<ToolExecutionListResponse> {
    return fetchJson<ToolExecutionListResponse>(
      `${API_BASE}/api/v1/activity/tools?limit=${limit}`,
      'Tool activity'
    );
  },

  // Doctors
  async getDoctors(specialty?: string, name?: string): Promise<DoctorListResponse> {
    const params = new URLSearchParams();
    if (specialty) params.append('specialty', specialty);
    if (name) params.append('name', name);
    const query = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<DoctorListResponse>(`${API_BASE}/api/v1/doctors${query}`, 'Doctors API');
  },

  async getDoctorDetail(doctorId: string): Promise<DoctorDetailResponse> {
    return fetchJson<DoctorDetailResponse>(
      `${API_BASE}/api/v1/doctors/${doctorId}`,
      'Doctor detail API'
    );
  },

  // Appointments
  async getAppointments(filters?: {
    status?: string;
    doctorId?: string;
    limit?: number;
    offset?: number;
  }): Promise<AppointmentListResponse> {
    const params = new URLSearchParams();
    if (filters?.status) params.append('status', filters.status);
    if (filters?.doctorId) params.append('doctor_id', filters.doctorId);
    if (filters?.limit) params.append('limit', String(filters.limit));
    if (filters?.offset) params.append('offset', String(filters.offset));
    const query = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<AppointmentListResponse>(
      `${API_BASE}/api/v1/appointments${query}`,
      'Appointments API'
    );
  },

  async getAppointmentDetail(appointmentId: string): Promise<AppointmentDTO> {
    return fetchJson<AppointmentDTO>(
      `${API_BASE}/api/v1/appointments/${appointmentId}`,
      'Appointment detail API'
    );
  },

  async cancelAppointment(appointmentId: string, reason?: string): Promise<AppointmentDTO> {
    return fetchJson<AppointmentDTO>(
      `${API_BASE}/api/v1/appointments/${appointmentId}/cancel`,
      'Appointment cancellation API',
      {
        method: 'POST',
        body: JSON.stringify({ cancellation_reason: reason || 'Cancelled via dashboard' }),
      }
    );
  },

  // Call Sessions & History
  async getCalls(filters?: { status?: string; limit?: number; offset?: number }): Promise<CallListResponse> {
    const params = new URLSearchParams();
    if (filters?.status) params.append('status', filters.status);
    if (filters?.limit) params.append('limit', String(filters.limit));
    if (filters?.offset) params.append('offset', String(filters.offset));
    const query = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<CallListResponse>(`${API_BASE}/api/v1/calls${query}`, 'Call sessions API');
  },

  async getCallDetail(callId: string): Promise<CallDetailResponse> {
    return fetchJson<CallDetailResponse>(
      `${API_BASE}/api/v1/calls/${callId}`,
      'Call session detail API'
    );
  },

  // Voice Worker Diagnostics & WebRTC Signaling
  async getWorkerHealth(): Promise<WorkerHealthResponse> {
    return fetchJson<WorkerHealthResponse>(`${VOICE_BASE}/health`, 'Voice worker health');
  },

  async postWebRtcOffer(payload: { sdp: string; type: string }): Promise<{
    sdp: string;
    type: RTCSdpType;
    pc_id: string;
    call_id?: string;
  }> {
    return fetchJson<{ sdp: string; type: RTCSdpType; pc_id: string; call_id?: string }>(
      `${VOICE_BASE}/webrtc/offer`,
      'Voice worker WebRTC signaling',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  async patchWebRtcIce(payload: {
    pc_id: string;
    candidates: Array<{ candidate: string; sdpMid: string; sdpMLineIndex: number }>;
  }): Promise<void> {
    await fetchJson<unknown>(`${VOICE_BASE}/webrtc/offer`, 'Voice worker ICE signaling', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
};
