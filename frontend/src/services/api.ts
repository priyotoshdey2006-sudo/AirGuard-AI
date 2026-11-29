import {
  CommunityReport,
  CurrentAQI,
  DailyForecast,
  ForecastData,
  HourlyForecast,
  IndoorGuidance,
  Pollutants,
  Provenance,
  RouteComparison,
  RoutinePlan,
  SensitivityLevel,
} from '../types';

type RawPollutantField = number | null | undefined | { concentration?: number | null };

interface RawProvenance {
  data_provenance?: string;
  source_provider?: string;
  native_atmospheric_model?: string;
  native_spatial_resolution?: string;
  model_valid_utc?: string;
  model_valid_local?: string;
}

interface RawProxy {
  proxy_index?: number | null;
  category?: string;
  dominant_pollutant?: string;
}

interface RawCurrentAQIResponse {
  latitude?: number;
  longitude?: number;
  location_name?: string;
  aqi_us?: number | null;
  aqi_european?: number | null;
  category?: string;
  category_color?: string;
  dominant_pollutant?: string;
  health_advice?: string;
  timestamp?: string;
  location?: CurrentAQI['location'];
  us_epa_model_proxy?: RawProxy;
  cpcb_model_proxy?: RawProxy;
  pollutants?: Record<string, RawPollutantField>;
  provenance?: RawProvenance | string;
}

interface RawHourlyForecastItem {
  time_local?: string;
  time_utc?: string;
  time?: string;
  us_proxy_index?: number | null;
  cpcb_proxy_index?: number | null;
  aqi_us?: number | null;
  pm2_5?: number | null;
  pm10?: number | null;
  category?: string | null;
}

interface RawForecastResponse {
  latitude?: number;
  longitude?: number;
  location?: { latitude?: number; longitude?: number };
  forecast_series?: RawHourlyForecastItem[];
  hourly?: RawHourlyForecastItem[];
  daily?: DailyForecast[];
  provenance?: RawProvenance | string;
}

interface RawIndoorScreeningResponse {
  outdoor_ambient_pm2_5?: number;
  scenario_based_heuristic_estimates?: {
    favorable_envelope_scenario_ug_m3?: number;
    unfavorable_envelope_scenario_ug_m3?: number;
  };
  purifier_engineering_estimate?: {
    equivalent_ach?: number;
  };
  ventilation_status?: {
    advisory?: string;
  };
}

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

function extractPollutantConcentration(field: RawPollutantField): number | null {
  if (field == null) return null;
  if (typeof field === 'number') return isNaN(field) ? null : field;
  if (typeof field === 'object' && field.concentration !== undefined) {
    if (field.concentration === null) return null;
    const num = Number(field.concentration);
    return isNaN(num) ? null : num;
  }
  const parsed = Number(field);
  return isNaN(parsed) ? null : parsed;
}

function getCategoryColor(aqi: number | null | undefined): string {
  if (aqi == null) return '#94a3b8';
  if (aqi <= 50) return '#10b981';
  if (aqi <= 100) return '#eab308';
  if (aqi <= 150) return '#f97316';
  if (aqi <= 200) return '#ef4444';
  if (aqi <= 300) return '#a855f7';
  return '#7f1d1d';
}

function getHealthAdvice(aqi: number | null | undefined): string {
  if (aqi == null) return 'Atmospheric measurement data currently unavailable.';
  if (aqi > 200) {
    return 'Severe air quality warning. Minimize outdoor exposure. Keep certified N95 respirators equipped if travelling outdoors and maintain active indoor HEPA filtration.';
  }
  if (aqi > 150) {
    return 'Unhealthy atmospheric conditions. Sensitive individuals and children should avoid prolonged outdoor exertion. Shift strenuous cardio routines indoors.';
  }
  if (aqi > 100) {
    return 'Unhealthy for sensitive groups. People with asthma or respiratory conditions should limit extended outdoor physical activity.';
  }
  if (aqi > 50) {
    return 'Moderate air quality. Acceptable for general public, though unusually sensitive individuals may experience mild respiratory irritation during peak hours.';
  }
  return 'Air quality is satisfactory and poses little or no health risk. Favorable conditions for outdoor recreation and natural home ventilation.';
}

function pm25ToUsAqi(pm25: number): number {
  const c = Math.max(0, pm25);
  const bands: Array<[number, number, number, number]> = [
    [0.0, 12.0, 0, 50],
    [12.0, 35.4, 51, 100],
    [35.4, 55.4, 101, 150],
    [55.4, 150.4, 151, 200],
    [150.4, 250.4, 201, 300],
    [250.4, 500.4, 301, 500],
  ];
  for (let i = 0; i < bands.length; i++) {
    const [bLo, bHi, iLo, iHi] = bands[i];
    const inRange = i === 0 ? c >= bLo && c <= bHi : c > bLo && c <= bHi;
    if (inRange) {
      return Math.round(((iHi - iLo) / (bHi - bLo)) * (c - bLo) + iLo);
    }
  }
  return 500;
}

export const api = {
  async getCurrentAQI(lat: number, lon: number): Promise<CurrentAQI> {
    const res = await fetch(`${API_BASE}/aqi/current?lat=${lat}&lon=${lon}`);
    const raw = await handleResponse<RawCurrentAQIResponse>(res);
    const provObj = typeof raw.provenance === 'object' ? raw.provenance : undefined;

    // Support both flattened and nested FastAPI CurrentAQIResponse schemas
    const latitude = typeof raw.latitude === 'number' ? raw.latitude : (raw.location?.latitude ?? lat);
    const longitude = typeof raw.longitude === 'number' ? raw.longitude : (raw.location?.longitude ?? lon);
    const aqiUs =
      typeof raw.aqi_us === 'number'
        ? raw.aqi_us
        : raw.us_epa_model_proxy?.proxy_index ?? raw.cpcb_model_proxy?.proxy_index ?? null;
    const aqiEuropean =
      typeof raw.aqi_european === 'number'
        ? raw.aqi_european
        : raw.cpcb_model_proxy?.proxy_index ?? raw.us_epa_model_proxy?.proxy_index ?? null;
    const category =
      raw.category ||
      raw.us_epa_model_proxy?.category ||
      raw.cpcb_model_proxy?.category ||
      'Moderate';
    const dominantPollutant =
      raw.dominant_pollutant ||
      raw.us_epa_model_proxy?.dominant_pollutant ||
      raw.cpcb_model_proxy?.dominant_pollutant ||
      'pm2_5';
    const provStr = provObj?.data_provenance || (typeof raw.provenance === 'string' ? raw.provenance : 'MODEL_ANALYSIS');
    const provenance: Provenance =
      provStr === 'MODEL_FORECAST' || provStr === 'FORECAST'
        ? 'FORECAST'
        : provStr === 'UNVERIFIED_ESTIMATE' || provStr === 'ESTIMATED'
        ? 'ESTIMATED'
        : 'MODEL_ANALYSIS';

    const rawPollutants = raw.pollutants || {};
    const pollutants: Pollutants = {
      pm2_5: extractPollutantConcentration(rawPollutants.pm2_5),
      pm10: extractPollutantConcentration(rawPollutants.pm10),
      o3: extractPollutantConcentration(rawPollutants.o3),
      no2: extractPollutantConcentration(rawPollutants.no2),
      so2: extractPollutantConcentration(rawPollutants.so2),
      co: extractPollutantConcentration(rawPollutants.co),
      uv_index: extractPollutantConcentration(rawPollutants.uv_index),
    };

    return {
      latitude,
      longitude,
      location_name: raw.location_name || raw.location?.timezone || 'Current Location',
      aqi_us: aqiUs,
      aqi_european: aqiEuropean,
      category,
      category_color: raw.category_color || getCategoryColor(aqiUs),
      dominant_pollutant: dominantPollutant,
      pollutants,
      health_advice: raw.health_advice || getHealthAdvice(aqiUs),
      provenance,
      timestamp:
        raw.timestamp ||
        provObj?.model_valid_local ||
        provObj?.model_valid_utc ||
        new Date().toISOString(),
      location: raw.location,
      us_epa_model_proxy: raw.us_epa_model_proxy,
      cpcb_model_proxy: raw.cpcb_model_proxy,
      source_provider: provObj?.source_provider || 'Open-Meteo Air Quality API',
      native_model: provObj?.native_atmospheric_model || 'ECMWF CAMS Global (IFS-AER)',
      native_resolution: provObj?.native_spatial_resolution || '0.4° (~45 km)',
      model_valid_utc: provObj?.model_valid_utc,
      model_valid_local: provObj?.model_valid_local,
    };
  },

  async getForecast(lat: number, lon: number): Promise<ForecastData> {
    const res = await fetch(`${API_BASE}/aqi/forecast?lat=${lat}&lon=${lon}`);
    const raw = await handleResponse<RawForecastResponse>(res);
    const provObj = typeof raw.provenance === 'object' ? raw.provenance : undefined;

    const hourly: HourlyForecast[] = (raw.forecast_series || raw.hourly || []).map((item) => ({
      time: item.time_local || item.time_utc || item.time || '',
      aqi_us: item.us_proxy_index ?? item.cpcb_proxy_index ?? item.aqi_us ?? 0,
      pm2_5: item.pm2_5 ?? 0,
      pm10: item.pm10 ?? 0,
      category: item.category || 'Moderate',
    }));

    const provStr = provObj?.data_provenance || (typeof raw.provenance === 'string' ? raw.provenance : 'FORECAST');
    const provenance: Provenance =
      provStr === 'MODEL_FORECAST' || provStr === 'FORECAST'
        ? 'FORECAST'
        : provStr === 'UNVERIFIED_ESTIMATE' || provStr === 'ESTIMATED'
        ? 'ESTIMATED'
        : 'OBSERVED';

    return {
      latitude: raw.latitude ?? raw.location?.latitude ?? lat,
      longitude: raw.longitude ?? raw.location?.longitude ?? lon,
      hourly,
      daily: raw.daily || [],
      provenance,
    };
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

    const outdoorPm25 = raw?.outdoor_ambient_pm2_5;
    const indoorPm25 = hasHepa
      ? raw?.scenario_based_heuristic_estimates?.favorable_envelope_scenario_ug_m3
      : raw?.scenario_based_heuristic_estimates?.unfavorable_envelope_scenario_ug_m3;
    const ach = raw?.purifier_engineering_estimate?.equivalent_ach;

    if (
      typeof outdoorPm25 !== 'number' ||
      !Number.isFinite(outdoorPm25) ||
      typeof indoorPm25 !== 'number' ||
      !Number.isFinite(indoorPm25) ||
      typeof ach !== 'number' ||
      !Number.isFinite(ach)
    ) {
      throw new Error('Upstream atmospheric indoor screening telemetry is unavailable.');
    }

    const indoorAqi = pm25ToUsAqi(indoorPm25);
    const indoorCategory =
      indoorAqi <= 50
        ? 'Good'
        : indoorAqi <= 100
        ? 'Moderate'
        : indoorAqi <= 150
        ? 'Unhealthy for Sensitive Groups'
        : indoorAqi <= 200
        ? 'Unhealthy'
        : indoorAqi <= 300
        ? 'Very Unhealthy'
        : 'Hazardous';

    return {
      outdoor_aqi: pm25ToUsAqi(outdoorPm25),
      estimated_indoor_aqi: indoorAqi,
      indoor_category: indoorCategory,
      window_advice:
        raw?.ventilation_status?.advisory ||
        (outdoorPm25 > 60
          ? 'Keep windows closed. Ambient particulate levels exceed safe ventilation threshold.'
          : 'Safe to open windows during favorable atmospheric dispersion periods.'),
      safe_ventilation_windows: [],
      hepa_runtime_recommendation_hours: hasHepa ? (outdoorPm25 > 100 ? 16 : 8) : 0,
      air_cleaner_speed: hasHepa ? (outdoorPm25 > 100 ? 'HIGH' : 'MEDIUM / AUTO') : 'OFF',
      tips: [
        `Purifier provides approximately ${ach.toFixed(1)} air changes per hour (ACH).`,
        'Ensure pre-filters are vacuumed bi-weekly to prevent CADR airflow degradation.',
        'Maintain indoor relative humidity between 30% and 50% for optimal respiratory comfort.',
      ],
      provenance: 'ESTIMATED',
    };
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
