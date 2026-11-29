import {
  CommunityReport,
  CurrentAQI,
  ForecastData,
  IndoorGuidance,
  RouteComparison,
  RoutinePlan,
  SensitivityLevel,
} from '../types';
import {
  buildIndoorGuidance,
  normalizeCurrentAQI,
  normalizeForecast,
  type RawCurrentAQIResponse,
  type RawForecastResponse,
  type RawIndoorScreeningResponse,
} from './aqiTransforms';

// In production on Vercel, requests are dispatched to the deployed Render backend via VITE_API_BASE_URL.
// In local development, it falls back to '/api/v1' which is proxied by Vite to http://localhost:8000.
const rawBase = (import.meta.env.VITE_API_BASE_URL || '').trim().replace(/\/+$/, '');
const API_BASE = rawBase ? (rawBase.endsWith('/api/v1') ? rawBase : `${rawBase}/api/v1`) : '/api/v1';

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`API Error [${res.status}]: ${errorText || res.statusText}`);
  }
  return res.json();
}

export const api = {
  async getCurrentAQI(lat: number, lon: number): Promise<CurrentAQI> {
    const res = await fetch(`${API_BASE}/aqi/current?lat=${lat}&lon=${lon}`);
    const raw = await handleResponse<RawCurrentAQIResponse>(res);
    return normalizeCurrentAQI(raw, lat, lon);
  },

  async getForecast(lat: number, lon: number): Promise<ForecastData> {
    const res = await fetch(`${API_BASE}/aqi/forecast?lat=${lat}&lon=${lon}`);
    const raw = await handleResponse<RawForecastResponse>(res);
    return normalizeForecast(raw, lat, lon);
  },

  async getIndoorGuidance(
    lat: number,
    lon: number,
    roomSqft: number = 350,
    hasHepa: boolean = true
  ): Promise<IndoorGuidance> {
    const roomAreaSqm = Math.max(5.0, Number((roomSqft * 0.092903).toFixed(1)));
    const cadr = hasHepa ? 250.0 : 0.0;
    const res = await fetch(
      `${API_BASE}/indoor/screening?lat=${lat}&lon=${lon}&room_area_sqm=${roomAreaSqm}&ceiling_height_m=2.6&purifier_cadr_m3h=${cadr}`
    );
    const raw = await handleResponse<RawIndoorScreeningResponse>(res);
    return buildIndoorGuidance(raw, hasHepa);
  },

  async getDailyRoutine(
    lat: number,
    lon: number,
    sensitivity: SensitivityLevel,
    activities: string[]
  ): Promise<RoutinePlan> {
    const res = await fetch(`${API_BASE}/recommendations/daily-routine`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        latitude: lat,
        longitude: lon,
        sensitivity_level: sensitivity,
        planned_activities: activities,
      }),
    });
    return handleResponse<RoutinePlan>(res);
  },

  async compareRoutes(
    originLat: number,
    originLon: number,
    destLat: number,
    destLon: number,
    originName: string = 'Origin',
    destName: string = 'Destination'
  ): Promise<RouteComparison> {
    const res = await fetch(`${API_BASE}/transport/compare-routes`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        origin_lat: originLat,
        origin_lon: originLon,
        dest_lat: destLat,
        dest_lon: destLon,
        origin_name: originName,
        dest_name: destName,
      }),
    });
    return handleResponse<RouteComparison>(res);
  },

  async getCommunityReports(
    lat?: number,
    lon?: number,
    radiusKm: number = 50,
    category?: string
  ): Promise<{ total: number; reports: CommunityReport[] }> {
    let url = `${API_BASE}/community/reports?radius_km=${radiusKm}`;
    if (lat !== undefined && lon !== undefined) {
      url += `&lat=${lat}&lon=${lon}`;
    }
    if (category) {
      url += `&category=${category}`;
    }
    const res = await fetch(url);
    return handleResponse<{ total: number; reports: CommunityReport[] }>(res);
  },

  async submitCommunityReport(report: {
    title: string;
    description: string;
    category: string;
    severity: number;
    latitude: number;
    longitude: number;
    reporter_name?: string;
  }): Promise<CommunityReport> {
    const res = await fetch(`${API_BASE}/community/reports`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(report),
    });
    return handleResponse<CommunityReport>(res);
  },

  async upvoteReport(reportId: string): Promise<{ id: string; upvotes_count: number; status: string }> {
    const res = await fetch(`${API_BASE}/community/reports/${reportId}/upvote`, {
      method: 'POST',
    });
    return handleResponse<{ id: string; upvotes_count: number; status: string }>(res);
  },

  async sendChatMessage(
    message: string,
    lat?: number,
    lon?: number,
    sensitivity: string = 'NORMAL',
    currentAqi?: number | null,
    category?: string,
    dominantPollutant?: string,
    locationName?: string
  ): Promise<{ reply: string; model_provider: string; suggested_followups: string[] }> {
    const res = await fetch(`${API_BASE}/assistant/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message,
        latitude: lat,
        longitude: lon,
        sensitivity_level: sensitivity,
        current_aqi: currentAqi != null ? currentAqi : undefined,
        category,
        dominant_pollutant: dominantPollutant,
        location_name: locationName,
      }),
    });
    return handleResponse<{ reply: string; model_provider: string; suggested_followups: string[] }>(res);
  },
};
