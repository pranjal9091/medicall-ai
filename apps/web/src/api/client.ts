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
import { getApiBaseUrl, getVoiceWorkerBaseUrl } from '../lib/env';

const API_BASE = getApiBaseUrl();
const VOICE_BASE = getVoiceWorkerBaseUrl();
const ADMIN_TOKEN_STORAGE_KEY = 'medicall_admin_token';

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

async function fetchJson<T>(url: string, options?: RequestInit): Promise<T> {
  const adminToken = getAdminSessionToken();
  const resp = await fetch(url, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(adminToken ? { 'X-Admin-Token': adminToken } : {}),
      ...options?.headers,
    },
  });

  if (!resp.ok) {
    let errorDetail = `Request failed with status ${resp.status}`;
    try {
      const errJson = await resp.json();
      if (errJson?.error?.message) {
        errorDetail = errJson.error.message;
      } else if (errJson?.detail) {
        errorDetail = typeof errJson.detail === 'string' ? errJson.detail : JSON.stringify(errJson.detail);
      }
    } catch {
      // ignore json parse error
    }
    throw new Error(errorDetail);
  }

  return resp.json();
}

export const api = {
  // Overview KPIs
  async getOverviewMetrics(): Promise<OverviewMetricsResponse> {
    return fetchJson<OverviewMetricsResponse>(`${API_BASE}/api/v1/overview/metrics`);
  },

  async getToolActivity(limit = 10): Promise<ToolExecutionListResponse> {
    return fetchJson<ToolExecutionListResponse>(`${API_BASE}/api/v1/activity/tools?limit=${limit}`);
  },

  // Doctors
  async getDoctors(specialty?: string, name?: string): Promise<DoctorListResponse> {
    const params = new URLSearchParams();
    if (specialty) params.append('specialty', specialty);
    if (name) params.append('name', name);
    const query = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<DoctorListResponse>(`${API_BASE}/api/v1/doctors${query}`);
  },

  async getDoctorDetail(doctorId: string): Promise<DoctorDetailResponse> {
    return fetchJson<DoctorDetailResponse>(`${API_BASE}/api/v1/doctors/${doctorId}`);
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
    return fetchJson<AppointmentListResponse>(`${API_BASE}/api/v1/appointments${query}`);
  },

  async getAppointmentDetail(appointmentId: string): Promise<AppointmentDTO> {
    return fetchJson<AppointmentDTO>(`${API_BASE}/api/v1/appointments/${appointmentId}`);
  },

  async cancelAppointment(appointmentId: string, reason?: string): Promise<AppointmentDTO> {
    return fetchJson<AppointmentDTO>(`${API_BASE}/api/v1/appointments/${appointmentId}/cancel`, {
      method: 'POST',
      body: JSON.stringify({ cancellation_reason: reason || 'Cancelled via dashboard' }),
    });
  },

  // Call Sessions & History
  async getCalls(filters?: { status?: string; limit?: number; offset?: number }): Promise<CallListResponse> {
    const params = new URLSearchParams();
    if (filters?.status) params.append('status', filters.status);
    if (filters?.limit) params.append('limit', String(filters.limit));
    if (filters?.offset) params.append('offset', String(filters.offset));
    const query = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<CallListResponse>(`${API_BASE}/api/v1/calls${query}`);
  },

  async getCallDetail(callId: string): Promise<CallDetailResponse> {
    return fetchJson<CallDetailResponse>(`${API_BASE}/api/v1/calls/${callId}`);
  },

  // Voice Worker Diagnostics
  async getWorkerHealth(): Promise<WorkerHealthResponse> {
    return fetchJson<WorkerHealthResponse>(`${VOICE_BASE}/health`);
  },
};
