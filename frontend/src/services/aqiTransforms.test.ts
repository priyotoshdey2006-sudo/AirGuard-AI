import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildIndoorGuidance,
  extractPollutantConcentration,
  normalizeCurrentAQI,
  normalizeForecast,
  pm25ToUsAqi,
} from './aqiTransforms.ts';

describe('pm25ToUsAqi', () => {
  it('computes exact US EPA breakpoints including 0 and high concentrations', () => {
    assert.equal(pm25ToUsAqi(0), 0);
    assert.equal(pm25ToUsAqi(12.0), 50);
    assert.equal(pm25ToUsAqi(35.4), 100);
    assert.equal(pm25ToUsAqi(90.0), 169);
    assert.equal(pm25ToUsAqi(600.0), 500);
  });
});

describe('extractPollutantConcentration', () => {
  it('preserves 0.0 and handles null, nested objects, and NaN safely', () => {
    assert.equal(extractPollutantConcentration(0), 0);
    assert.equal(extractPollutantConcentration({ concentration: 0 }), 0);
    assert.equal(extractPollutantConcentration({ concentration: 42.5 }), 42.5);
    assert.equal(extractPollutantConcentration({ concentration: null }), null);
    assert.equal(extractPollutantConcentration(null), null);
    assert.equal(extractPollutantConcentration(undefined), null);
    assert.equal(extractPollutantConcentration(Number.NaN), null);
  });
});

describe('normalizeCurrentAQI', () => {
  it('normalizes nested FastAPI CurrentAQIResponse and preserves null pollutants', () => {
    const result = normalizeCurrentAQI(
      {
        location: { latitude: 28.6139, longitude: 77.209, timezone: 'Asia/Kolkata' },
        us_epa_model_proxy: { proxy_index: 169, category: 'Unhealthy', dominant_pollutant: 'pm2_5' },
        cpcb_model_proxy: { proxy_index: 200, category: 'Moderate', dominant_pollutant: 'pm2_5' },
        pollutants: {
          pm2_5: { concentration: 90 },
          pm10: { concentration: 150 },
          o3: { concentration: null },
          no2: { concentration: 0 },
          so2: { concentration: 12 },
          co: { concentration: 0.85 },
          uv_index: { concentration: 3.2 },
        },
        provenance: {
          data_provenance: 'MODEL_ANALYSIS',
          source_provider: 'Open-Meteo Air Quality API',
          model_valid_utc: '2026-11-29T10:00:00Z',
        },
      },
      28.6139,
      77.209
    );

    assert.equal(result.aqi_us, 169);
    assert.equal(result.aqi_european, 200);
    assert.equal(result.pollutants.pm2_5, 90);
    assert.equal(result.pollutants.no2, 0);
    assert.equal(result.pollutants.o3, null);
    assert.equal(result.provenance, 'MODEL_ANALYSIS');
  });
});

describe('normalizeForecast', () => {
  it('maps forecast_series items cleanly', () => {
    const forecast = normalizeForecast(
      {
        location: { latitude: 28.6139, longitude: 77.209 },
        provenance: { data_provenance: 'MODEL_FORECAST' },
        forecast_series: [
          {
            time_local: '2026-11-29T15:30:00+05:30',
            us_proxy_index: 169,
            pm2_5: 90,
            pm10: 150,
            category: 'Moderate',
          },
        ],
      },
      28.6139,
      77.209
    );

    assert.equal(forecast.provenance, 'FORECAST');
    assert.equal(forecast.hourly.length, 1);
    assert.equal(forecast.hourly[0].aqi_us, 169);
  });
});

describe('buildIndoorGuidance (Zero-Fabrication)', () => {
  it('throws when upstream PM2.5 or scenario estimates are missing', () => {
    assert.throws(
      () => buildIndoorGuidance({}, true),
      /Upstream atmospheric indoor screening telemetry is unavailable/
    );
    assert.throws(
      () =>
        buildIndoorGuidance(
          {
            outdoor_ambient_pm2_5: 90,
            scenario_based_heuristic_estimates: {},
            purifier_engineering_estimate: { equivalent_ach: 3.8 },
          },
          true
        ),
      /Upstream atmospheric indoor screening telemetry is unavailable/
    );
  });

  it('computes accurate US EPA AQI and preserves 0.0 PM2.5 without fabricating windows', () => {
    const clean = buildIndoorGuidance(
      {
        outdoor_ambient_pm2_5: 0,
        scenario_based_heuristic_estimates: {
          favorable_envelope_scenario_ug_m3: 0,
          unfavorable_envelope_scenario_ug_m3: 0,
        },
        purifier_engineering_estimate: { equivalent_ach: 3.85 },
        ventilation_status: { advisory: 'Natural window cross-ventilation is favorable.' },
      },
      true
    );

    assert.equal(clean.outdoor_aqi, 0);
    assert.equal(clean.estimated_indoor_aqi, 0);
    assert.equal(clean.indoor_category, 'Good');
    assert.deepEqual(clean.safe_ventilation_windows, []);
    assert.equal(clean.provenance, 'ESTIMATED');
  });
});
