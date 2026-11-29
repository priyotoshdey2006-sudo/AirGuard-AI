"""Regression tests for CORS credential guard and Zero-Fabrication endpoint fixes."""

from unittest.mock import patch
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

import app.main as app_main
from app.core.rate_limiter import SlidingWindowRateLimiter
from app.main import app, get_cors_middleware_kwargs
from app.schemas.transport import RouteCompareRequest
from app.services.impact_calculator import impact_calculator
from app.services.open_meteo import open_meteo_service, reset_runtime_caches


HIGH_POLLUTION_METEO_PAYLOAD = {
    "latitude": 28.625,
    "longitude": 77.25,
    "utc_offset_seconds": 19800,
    "timezone": "Asia/Kolkata",
    "timezone_abbreviation": "IST",
    "elevation": 216.0,
    "current": {
        "time": "2026-11-21T10:00",
        "interval": 3600,
        "pm10": 150.0,
        "pm2_5": 90.0,  # US EPA AQI = 169 (> 150), CPCB = 200
        "carbon_monoxide": 850.0,
        "nitrogen_dioxide": 60.0,
        "sulphur_dioxide": 12.0,
        "ozone": 42.0,
        "uv_index": 3.2,
    },
    "hourly": {
        "time": [f"2026-11-21T{h:02d}:00" for h in range(24)],
        "pm10": [150.0] * 24,
        "pm2_5": [90.0] * 24,
        "carbon_monoxide": [850.0] * 24,
        "nitrogen_dioxide": [60.0] * 24,
        "sulphur_dioxide": [12.0] * 24,
        "ozone": [42.0] * 24,
        "uv_index": [3.0] * 24,
    },
}


@pytest.fixture
def isolated_db_and_caches(tmp_path):
    """Isolate database sessions and caches for regression endpoint tests."""
    from app.db import session as db_session

    orig_engine = db_session.engine
    orig_session_local = db_session.SessionLocal
    orig_async_engine = db_session.async_engine
    orig_async_session_local = db_session.AsyncSessionLocal

    db_path = tmp_path / "regression_test.db"
    sync_eng = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    async_eng = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})

    db_session.engine = sync_eng
    db_session.SessionLocal = sessionmaker(bind=sync_eng, autocommit=False, autoflush=False)
    db_session.async_engine = async_eng
    db_session.AsyncSessionLocal = async_sessionmaker(bind=async_eng, expire_on_commit=False, autoflush=False)

    db_session.init_db()
    reset_runtime_caches()
    SlidingWindowRateLimiter.reset_all()
    orig_client = open_meteo_service._client

    yield

    open_meteo_service._client = orig_client
    reset_runtime_caches()
    SlidingWindowRateLimiter.reset_all()
    db_session.engine = orig_engine
    db_session.SessionLocal = orig_session_local
    db_session.async_engine = orig_async_engine
    db_session.AsyncSessionLocal = orig_async_session_local
    sync_eng.dispose()
    async_eng.sync_engine.dispose()


def test_cors_wildcard_disables_allow_credentials_and_warns_in_production():
    """Wildcard CORS must disable allow_credentials and emit a warning in production."""
    with patch.object(app_main.logger, "warning", wraps=app_main.logger.warning) as mock_warn:
        prod_kwargs = get_cors_middleware_kwargs(
            ["https://airguard-ai.vercel.app", "*"],
            "production",
        )

    assert prod_kwargs["allow_credentials"] is False
    assert "*" in prod_kwargs["allow_origins"]
    assert mock_warn.call_count == 1
    assert "Wildcard '*' origin is active" in mock_warn.call_args[0][0]


def test_cors_explicit_origins_keep_allow_credentials_enabled():
    """Explicit Vercel/Render origins must keep allow_credentials=True without warnings."""
    with patch.object(app_main.logger, "warning", wraps=app_main.logger.warning) as mock_warn:
        prod_kwargs = get_cors_middleware_kwargs(
            ["https://airguard-ai.vercel.app", "http://localhost:5173"],
            "production",
        )

    assert prod_kwargs["allow_credentials"] is True
    assert prod_kwargs["allow_origins"] == ["https://airguard-ai.vercel.app", "http://localhost:5173"]
    assert mock_warn.call_count == 0


def test_transport_compare_routes_uses_live_aqi_not_hardcoded_75(isolated_db_and_caches):
    """compare-routes must use real US EPA proxy AQI (169 -> METRO cleanest) instead of falling back to 75."""
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=HIGH_POLLUTION_METEO_PAYLOAD))
    )
    client = TestClient(app)

    payload = {
        "origin_lat": 28.6139,
        "origin_lon": 77.2090,
        "dest_lat": 28.6500,
        "dest_lon": 77.2500,
        "distance_km": 6.0,
        "origin_name": "Connaught Place",
        "dest_name": "Civil Lines",
    }
    res = client.post("/api/v1/transport/compare-routes", json=payload)
    assert res.status_code == 200
    data = res.json()

    # At AQI 169 (> 150), METRO must be recommended as cleanest_mode (not BICYCLE as AQI=75 would yield)
    assert data["cleanest_mode"] == "METRO"
    walk_opt = next(o for o in data["options"] if o["mode"] == "WALK")
    # Walk: 6km / 4.5kmh = 80.0 min * 18.0 L/min * 1.0 * 169 / 1000 = 243.4 (vs 108.0 at AQI=75)
    assert walk_opt["aqi_exposure_score"] > 200.0


def test_transport_compare_routes_returns_503_when_upstream_fails(isolated_db_and_caches):
    """compare-routes must return HTTP 503 with zero synthetic fallback when upstream fails."""
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, json={"error": "down"}))
    )
    client = TestClient(app)

    res = client.post(
        "/api/v1/transport/compare-routes",
        json={
            "origin_lat": 28.6139,
            "origin_lon": 77.2090,
            "dest_lat": 28.6500,
            "dest_lon": 77.2500,
        },
    )
    assert res.status_code == 503
    body = res.json()
    assert body["error_type"] == "UpstreamServiceUnavailable"
    assert body["zero_fabrication_policy"] == "Enforced. No synthetic data generated."


def test_transport_compare_routes_returns_503_when_proxy_aqi_missing(isolated_db_and_caches):
    """compare-routes must return HTTP 503 when upstream provides no valid AQI proxy index."""
    empty_payload = {
        "latitude": 28.625,
        "longitude": 77.25,
        "utc_offset_seconds": 0,
        "timezone": "UTC",
        "current": {"time": "2026-11-21T10:00"},
        "hourly": {"time": ["2026-11-21T10:00"]},
    }
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=empty_payload))
    )
    client = TestClient(app)

    res = client.post(
        "/api/v1/transport/compare-routes",
        json={
            "origin_lat": 28.6139,
            "origin_lon": 77.2090,
            "dest_lat": 28.6500,
            "dest_lon": 77.2500,
        },
    )
    assert res.status_code == 503
    assert res.json()["error_type"] == "UpstreamServiceUnavailable"


def test_indoor_screening_preserves_zero_pm25_and_rejects_null_pm25(isolated_db_and_caches):
    """indoor/screening must preserve 0.0 PM2.5 (not replace with 45.0) and return 503 when PM2.5 is null."""
    zero_payload = {
        "latitude": 28.625,
        "longitude": 77.25,
        "utc_offset_seconds": 0,
        "timezone": "UTC",
        "current": {"time": "2026-11-21T10:00", "pm2_5": 0.0},
        "hourly": {"time": ["2026-11-21T10:00"], "pm2_5": [0.0]},
    }
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=zero_payload))
    )
    client = TestClient(app)

    res_zero = client.get("/api/v1/indoor/screening?lat=28.6139&lon=77.2090")
    assert res_zero.status_code == 200
    assert res_zero.json()["outdoor_ambient_pm2_5"] == 0.0

    reset_runtime_caches()
    null_payload = {
        "latitude": 28.625,
        "longitude": 77.25,
        "utc_offset_seconds": 0,
        "timezone": "UTC",
        "current": {"time": "2026-11-21T10:00", "pm2_5": None},
        "hourly": {"time": ["2026-11-21T10:00"], "pm2_5": [None]},
    }
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=null_payload))
    )

    res_null = client.post(
        "/api/v1/indoor/screening",
        json={"latitude": 19.0760, "longitude": 72.8777, "room_area_sqm": 25.0},
    )
    assert res_null.status_code == 503
    assert res_null.json()["error_type"] == "UpstreamServiceUnavailable"


def test_recommendations_daily_routine_returns_503_when_proxy_unavailable(isolated_db_and_caches):
    """daily-routine must return HTTP 503 instead of fabricating AQI=50 when proxies are null."""
    empty_payload = {
        "latitude": 28.625,
        "longitude": 77.25,
        "utc_offset_seconds": 0,
        "timezone": "UTC",
        "current": {"time": "2026-11-21T10:00"},
        "hourly": {"time": ["2026-11-21T10:00"]},
    }
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=empty_payload))
    )
    client = TestClient(app)

    res = client.post(
        "/api/v1/recommendations/daily-routine",
        json={
            "latitude": 28.6139,
            "longitude": 77.2090,
            "sensitivity_level": "NORMAL",
            "planned_activities": ["Morning Walk"],
        },
    )
    assert res.status_code == 503
    assert res.json()["error_type"] == "UpstreamServiceUnavailable"


def test_impact_calculator_long_distance_does_not_report_filtered_bicycle_mode():
    """For > 25 km routes where BICYCLE is omitted, cleanest/lowest_carbon modes must exist in options."""
    req = RouteCompareRequest(
        origin_lat=28.6139,
        origin_lon=77.2090,
        dest_lat=28.9000,
        dest_lon=77.5000,
        distance_km=40.0,
    )
    result = impact_calculator.calculate_route_comparison(req, current_ambient_aqi=80)
    option_modes = {opt.mode for opt in result.options}
    assert "BICYCLE" not in option_modes
    assert result.cleanest_mode in option_modes
    assert result.lowest_carbon_mode in option_modes


def test_rate_limiter_exempts_root_health_probe():
    """Root /health liveness probe must remain exempt even when API rate limit is exhausted."""
    test_app = FastAPI()
    test_app.add_middleware(SlidingWindowRateLimiter, max_requests=1, window_seconds=60)

    @test_app.get("/health")
    def root_health():
        return {"status": "healthy"}

    @test_app.get("/api/v1/ping")
    def ping():
        return {"ok": True}

    client = TestClient(test_app)
    assert client.get("/api/v1/ping").status_code == 200
    assert client.get("/api/v1/ping").status_code == 429
    assert client.get("/health").status_code == 200
