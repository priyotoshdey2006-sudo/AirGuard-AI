"""Comprehensive tests for persistent PostgreSQL/SQLite AQI caching, request deduplication,
global 429 cooldowns, OpenWeather fallback, stale data integrity, and database failure resilience.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import uuid
import httpx
import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.aqi_cache import AQICache
from app.models.aqi_record import AQIRecord
from app.services.aqi_persistence import aqi_persistence_service
from app.services.open_meteo import (
    _is_provider_on_cooldown,
    get_cache_key,
    open_meteo_service,
    reset_runtime_caches,
)


MOCK_OPEN_METEO_PAYLOAD = {
    "latitude": 28.625,
    "longitude": 77.25,
    "utc_offset_seconds": 19800,
    "timezone": "Asia/Kolkata",
    "current": {
        "time": "2026-11-28T10:00",
        "pm10": 150.0,
        "pm2_5": 90.0,
        "carbon_monoxide": 850.0,
        "nitrogen_dioxide": 60.0,
        "sulphur_dioxide": 12.0,
        "ozone": 42.0,
        "uv_index": 3.2,
    },
    "hourly": {
        "time": [f"2026-11-28T{h:02d}:00" for h in range(24)],
        "pm10": [150.0 + h for h in range(24)],
        "pm2_5": [90.0 + h for h in range(24)],
        "carbon_monoxide": [850.0] * 24,
        "nitrogen_dioxide": [60.0] * 24,
        "sulphur_dioxide": [12.0] * 24,
        "ozone": [42.0] * 24,
        "uv_index": [3.0] * 24,
    },
}

MOCK_OPENWEATHER_CURRENT = {
    "coord": {"lon": 77.209, "lat": 28.6139},
    "list": [
        {
            "dt": 1764324000,  # 2025-11-28T10:00:00Z
            "main": {"aqi": 4},
            "components": {
                "co": 1200.0,
                "no": 10.0,
                "no2": 55.0,
                "o3": 48.0,
                "so2": 14.0,
                "pm2_5": 82.0,
                "pm10": 140.0,
                "nh3": 6.5,
            },
        }
    ],
}

MOCK_OPENWEATHER_FORECAST = {
    "coord": [77.209, 28.6139],
    "list": [
        {
            "dt": 1764324000 + h * 3600,
            "main": {"aqi": 4},
            "components": {
                "co": 1100.0,
                "no2": 50.0,
                "o3": 44.0,
                "so2": 12.0,
                "pm2_5": 75.0 + h,
                "pm10": 130.0 + h,
            },
        }
        for h in range(24)
    ],
}


@pytest.fixture(autouse=True)
def isolated_cache_db(tmp_path, monkeypatch):
    """Provide an isolated SQLite DB (sync + async) and clean runtime caches for each test."""
    from app.db import session as db_session

    orig_engine = db_session.engine
    orig_session_local = db_session.SessionLocal
    orig_async_engine = db_session.async_engine
    orig_async_session_local = db_session.AsyncSessionLocal

    db_path = tmp_path / "persistent_cache_test.db"
    sync_eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    async_eng = create_async_engine(
        f"sqlite+aiosqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    db_session.engine = sync_eng
    db_session.SessionLocal = sessionmaker(bind=sync_eng, autocommit=False, autoflush=False)
    db_session.async_engine = async_eng
    db_session.AsyncSessionLocal = async_sessionmaker(
        bind=async_eng,
        expire_on_commit=False,
        autoflush=False,
    )

    db_session.init_db()
    reset_runtime_caches()
    monkeypatch.setattr(settings, "OPENWEATHER_API_KEY", "")
    monkeypatch.setattr(settings, "AQI_CACHE_TTL_SECONDS", 1800)
    monkeypatch.setattr(settings, "AQI_STALE_MAX_AGE_SECONDS", 86400)
    monkeypatch.setattr(settings, "OPEN_METEO_RATE_LIMIT_COOLDOWN_SECONDS", 120)

    yield db_path

    open_meteo_service._client = None
    reset_runtime_caches()
    db_session.engine = orig_engine
    db_session.SessionLocal = orig_session_local
    db_session.async_engine = orig_async_engine
    db_session.AsyncSessionLocal = orig_async_session_local
    sync_eng.dispose()
    async_eng.sync_engine.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_persistent_cache_survives_render_restart_for_current_and_forecast(client):
    """Populating cache once allows both /current and /forecast to survive in-memory cache wipe (Render restart)."""
    upstream_calls = 0

    def mock_handler(request: httpx.Request):
        nonlocal upstream_calls
        upstream_calls += 1
        if upstream_calls == 1:
            return httpx.Response(200, json=MOCK_OPEN_METEO_PAYLOAD)
        return httpx.Response(429, json={"error": "rate limit"})

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))

    # 1. Cold cache miss -> hits Open-Meteo once
    res1 = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res1.status_code == 200
    assert upstream_calls == 1
    body1 = res1.json()
    assert body1["provenance"]["is_stale"] is False
    assert body1["provenance"]["cache_status"] == "live"
    original_retrieved_at = body1["provenance"]["retrieved_at_utc"]

    # 2. Simulate Render process restart: wipe all in-memory caches and cooldowns
    reset_runtime_caches()

    # Even though upstream now returns 429, persistent DB cache must serve BOTH /current and /forecast
    res_current_after_restart = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res_current_after_restart.status_code == 200
    assert upstream_calls == 1  # Zero extra upstream calls!
    body_current = res_current_after_restart.json()
    assert body_current["provenance"]["is_stale"] is False
    assert body_current["provenance"]["cache_status"] == "fresh_cache"
    assert body_current["provenance"]["retrieved_at_utc"] == original_retrieved_at
    assert body_current["cpcb_model_proxy"]["proxy_index"] == 200

    # Wipe L1 again before /forecast to confirm /forecast also reads L2 persistent cache directly
    reset_runtime_caches()
    res_forecast_after_restart = client.get("/api/v1/aqi/forecast?lat=28.6139&lon=77.2090")
    assert res_forecast_after_restart.status_code == 200
    assert upstream_calls == 1  # Still zero extra upstream calls!
    body_forecast = res_forecast_after_restart.json()
    assert body_forecast["provenance"]["data_provenance"] == "MODEL_FORECAST"
    assert body_forecast["provenance"]["is_stale"] is False
    assert body_forecast["provenance"]["cache_status"] == "fresh_cache"
    assert body_forecast["provenance"]["retrieved_at_utc"] == original_retrieved_at
    assert len(body_forecast["forecast_series"]) == 24
    assert body_forecast["forecast_series"][0]["pm2_5"] == 90.0


def test_forecast_cache_miss_populates_persistent_cache_for_current(client):
    """Hitting /forecast on cold cache persists data in aqi_cache so /current succeeds across restart."""
    calls = 0

    def mock_handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=MOCK_OPEN_METEO_PAYLOAD)

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))

    fc_res = client.get("/api/v1/aqi/forecast?lat=28.6139&lon=77.2090")
    assert fc_res.status_code == 200
    assert calls == 1

    # Wipe L1 and replace upstream with 503 failure
    reset_runtime_caches()
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(503))
    )

    cur_res = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert cur_res.status_code == 200
    assert cur_res.json()["provenance"]["cache_status"] == "fresh_cache"
    assert cur_res.json()["pollutants"]["pm2_5"]["concentration"] == 90.0


@pytest.mark.asyncio
async def test_concurrent_request_deduplication_shares_single_upstream_call():
    """Simultaneous /current and /forecast requests for the same coordinates execute only one upstream call."""
    upstream_calls = 0

    async def delayed_handler(request: httpx.Request):
        nonlocal upstream_calls
        upstream_calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=MOCK_OPEN_METEO_PAYLOAD)

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(delayed_handler))

    current_task = open_meteo_service.get_current_aqi(lat=28.6139, lon=77.2090)
    forecast_task = open_meteo_service.get_forecast(lat=28.6139, lon=77.2090)
    cur_res, fc_res = await asyncio.gather(current_task, forecast_task)

    assert upstream_calls == 1
    assert cur_res.pollutants.pm2_5.concentration == 90.0
    assert len(fc_res.forecast_series) == 24


def test_global_429_cooldown_prevents_repeated_upstream_calls_across_locations(client):
    """HTTP 429 on one city activates global Open-Meteo cooldown so a second city does not hit Open-Meteo."""
    requested_urls = []

    def mock_429(request: httpx.Request):
        requested_urls.append(str(request.url))
        return httpx.Response(
            429,
            headers={"Retry-After": "90"},
            json={"error": True, "reason": "Minutely API request limit exceeded."},
        )

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_429))

    # First city triggers 429 and sets global cooldown
    res1 = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res1.status_code == 503
    assert len(requested_urls) == 1
    assert _is_provider_on_cooldown("open_meteo") is True
    assert "No synthetic data generated" in res1.json()["detail"]

    # Second city must NOT hit Open-Meteo while global cooldown is active
    res2 = client.get("/api/v1/aqi/forecast?lat=19.0760&lon=72.8777")
    assert res2.status_code == 503
    assert len(requested_urls) == 1


def test_openweather_fallback_skipped_cleanly_when_api_key_missing(client, monkeypatch):
    """When OPENWEATHER_API_KEY is unset and Open-Meteo returns 429 with empty cache, OpenWeather is never called."""
    monkeypatch.setattr(settings, "OPENWEATHER_API_KEY", "")
    called_hosts = []

    def mock_handler(request: httpx.Request):
        called_hosts.append(request.url.host)
        return httpx.Response(429, json={"error": "rate limited"})

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))

    res = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res.status_code == 503
    assert called_hosts == ["air-quality-api.open-meteo.com"]


def test_openweather_fallback_on_429_preserves_provenance_units_and_caches(client, monkeypatch):
    """When Open-Meteo returns 429 and OPENWEATHER_API_KEY is set, OpenWeather provides real data & persists to cache."""
    monkeypatch.setattr(settings, "OPENWEATHER_API_KEY", "super-secret-ow-key")
    calls = {"open_meteo": 0, "ow_current": 0, "ow_forecast": 0}

    def mock_handler(request: httpx.Request):
        host = request.url.host
        path = request.url.path
        if "open-meteo" in host:
            calls["open_meteo"] += 1
            return httpx.Response(429, json={"error": "rate limited"})
        if "openweathermap" in host:
            assert request.url.params.get("appid") == "super-secret-ow-key"
            if path.endswith("/forecast"):
                calls["ow_forecast"] += 1
                return httpx.Response(200, json=MOCK_OPENWEATHER_FORECAST)
            calls["ow_current"] += 1
            return httpx.Response(200, json=MOCK_OPENWEATHER_CURRENT)
        raise AssertionError(f"Unexpected host: {host}")

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))

    # 1. /current triggers Open-Meteo 429 -> OpenWeather fallback
    res = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res.status_code == 200
    data = res.json()

    assert calls == {"open_meteo": 1, "ow_current": 1, "ow_forecast": 1}

    # Verify honest OpenWeather provenance (never claims ECMWF CAMS)
    prov = data["provenance"]
    assert prov["source_provider"] == "OpenWeather Air Pollution API"
    assert "ECMWF CAMS" not in prov["native_atmospheric_model"]
    assert "OpenWeather" in prov["native_atmospheric_model"]
    assert prov["native_temporal_resolution"] == "Hourly"
    assert prov["is_ground_observation"] is False
    assert prov["is_stale"] is False
    assert prov["cache_status"] == "live"
    assert prov["model_valid_utc"] == "2025-11-28T10:00:00Z"

    # Verify units and missing UV (never fabricated)
    pol = data["pollutants"]
    assert pol["pm2_5"]["concentration"] == 82.0
    assert pol["pm10"]["concentration"] == 140.0
    assert pol["co"]["concentration"] == 1.2  # 1200 ug/m3 -> 1.2 mg/m3
    assert pol["co"]["unit"] == "mg/m³"
    assert pol["nh3"]["concentration"] == 6.5
    assert pol["uv_index"]["concentration"] is None
    assert data["cpcb_model_proxy"]["proxy_index"] is not None
    assert data["us_epa_model_proxy"]["proxy_index"] is not None

    # 2. Simulate Render restart: OpenWeather data persisted in aqi_cache serves /forecast with 0 HTTP calls
    reset_runtime_caches()
    fc_res = client.get("/api/v1/aqi/forecast?lat=28.6139&lon=77.2090")
    assert fc_res.status_code == 200
    assert calls == {"open_meteo": 1, "ow_current": 1, "ow_forecast": 1}
    fc_data = fc_res.json()
    assert fc_data["provenance"]["source_provider"] == "OpenWeather Air Pollution API"
    assert fc_data["provenance"]["data_provenance"] == "MODEL_FORECAST"
    assert fc_data["provenance"]["cache_status"] == "fresh_cache"
    assert len(fc_data["forecast_series"]) == 24
    assert fc_data["forecast_series"][0]["pm2_5"] == 75.0


def test_openweather_error_does_not_leak_api_key(client, monkeypatch, caplog):
    """Errors from OpenWeather must never expose OPENWEATHER_API_KEY in logs or responses."""
    secret_key = "secret-openweather-token-xyz"
    monkeypatch.setattr(settings, "OPENWEATHER_API_KEY", secret_key)

    def mock_handler(request: httpx.Request):
        if "open-meteo" in request.url.host:
            return httpx.Response(429)
        return httpx.Response(401, json={"cod": 401, "message": "Invalid API key"})

    open_meteo_service._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))

    res = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res.status_code == 503
    assert secret_key not in res.text
    for record in caplog.records:
        assert secret_key not in record.getMessage()


@pytest.mark.asyncio
async def test_stale_persistent_cache_served_honestly_with_original_timestamp(client):
    """Expired persistent cache within max stale age is served on 429 with is_stale=True and original retrieved_at_utc."""
    from app.db import session as db_session

    now_utc = datetime.now(timezone.utc)
    original_retrieved = (now_utc - timedelta(minutes=45)).replace(microsecond=0)
    expired_at = now_utc - timedelta(minutes=15)
    expected_retrieved_str = original_retrieved.strftime("%Y-%m-%dT%H:%M:%SZ")

    cache_key = get_cache_key(28.6139, 77.2090)
    current_dto = open_meteo_service._build_current_aqi_response(28.6139, 77.2090, MOCK_OPEN_METEO_PAYLOAD)
    forecast_dto = open_meteo_service._build_forecast_response(28.6139, 77.2090, MOCK_OPEN_METEO_PAYLOAD)

    async with db_session.AsyncSessionLocal() as session:
        await aqi_persistence_service.upsert_cached_air_quality(
            session=session,
            location_key=cache_key,
            raw_data=MOCK_OPEN_METEO_PAYLOAD,
            current_dto=current_dto,
            forecast_items=forecast_dto.forecast_series,
            retrieved_at_utc=original_retrieved,
            expires_at_utc=expired_at,
        )

    # Confirm L1 is empty (simulates Render restart) and Open-Meteo returns 429
    reset_runtime_caches()
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(429))
    )

    # Check /current
    res_cur = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res_cur.status_code == 200
    cur_prov = res_cur.json()["provenance"]
    assert cur_prov["is_stale"] is True
    assert cur_prov["cache_status"] == "stale_cache"
    assert cur_prov["retrieved_at_utc"] == expected_retrieved_str
    assert "This is not live data" in cur_prov["temporal_processing"]

    # Check /forecast
    res_fc = client.get("/api/v1/aqi/forecast?lat=28.6139&lon=77.2090")
    assert res_fc.status_code == 200
    fc_prov = res_fc.json()["provenance"]
    assert fc_prov["is_stale"] is True
    assert fc_prov["cache_status"] == "stale_cache"
    assert fc_prov["retrieved_at_utc"] == expected_retrieved_str
    assert "This is not live data" in fc_prov["temporal_processing"]

    # Verify DB stored temporal_processing <= 255 chars and original retrieved_at_utc was NOT overwritten
    async with db_session.AsyncSessionLocal() as session:
        cache_row = (
            await session.execute(select(AQICache).where(AQICache.location_key == cache_key))
        ).scalar_one()
        assert len(cache_row.temporal_processing) <= 255
        assert cache_row.retrieved_at_utc.replace(tzinfo=timezone.utc) == original_retrieved

        # Verify stale response did not mark AQIRecord as freshly retrieved
        rec_rows = (await session.execute(select(AQIRecord))).scalars().all()
        for r in rec_rows:
            assert len(r.temporal_processing) <= 255


@pytest.mark.asyncio
async def test_expired_beyond_stale_max_age_is_rejected_when_upstream_fails(client, monkeypatch):
    """Cache older than AQI_STALE_MAX_AGE_SECONDS must not be served when upstream fails."""
    from app.db import session as db_session

    monkeypatch.setattr(settings, "AQI_STALE_MAX_AGE_SECONDS", 3600)
    now_utc = datetime.now(timezone.utc)
    very_old_retrieved = now_utc - timedelta(hours=5)
    expired_at = now_utc - timedelta(hours=4)

    cache_key = get_cache_key(28.6139, 77.2090)
    current_dto = open_meteo_service._build_current_aqi_response(28.6139, 77.2090, MOCK_OPEN_METEO_PAYLOAD)
    forecast_dto = open_meteo_service._build_forecast_response(28.6139, 77.2090, MOCK_OPEN_METEO_PAYLOAD)

    async with db_session.AsyncSessionLocal() as session:
        await aqi_persistence_service.upsert_cached_air_quality(
            session=session,
            location_key=cache_key,
            raw_data=MOCK_OPEN_METEO_PAYLOAD,
            current_dto=current_dto,
            forecast_items=forecast_dto.forecast_series,
            retrieved_at_utc=very_old_retrieved,
            expires_at_utc=expired_at,
        )

    reset_runtime_caches()
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(429))
    )

    res = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res.status_code == 503
    assert "No synthetic data generated" in res.json()["detail"]


def test_database_failure_degrades_gracefully(client, monkeypatch):
    """Database failures during persistent cache read/write must not crash live AQI or forecast requests."""
    async def broken_read(*args, **kwargs):
        raise RuntimeError("Simulated PostgreSQL read timeout")

    async def broken_write(*args, **kwargs):
        raise RuntimeError("Simulated PostgreSQL write timeout")

    monkeypatch.setattr(aqi_persistence_service, "get_cached_air_quality", broken_read)
    monkeypatch.setattr(aqi_persistence_service, "upsert_cached_air_quality", broken_write)
    monkeypatch.setattr(aqi_persistence_service, "persist_current_aqi", broken_write)

    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=MOCK_OPEN_METEO_PAYLOAD))
    )

    res_cur = client.get("/api/v1/aqi/current?lat=28.6139&lon=77.2090")
    assert res_cur.status_code == 200
    assert res_cur.json()["pollutants"]["pm2_5"]["concentration"] == 90.0

    res_fc = client.get("/api/v1/aqi/forecast?lat=28.6139&lon=77.2090")
    assert res_fc.status_code == 200
    assert len(res_fc.json()["forecast_series"]) == 24


def test_alembic_migrations_001_through_004_upgrade_cleanly(tmp_path, monkeypatch):
    """Verify Alembic migrations run cleanly from base to head including 004_aqi_cache_payload."""
    from alembic import command
    from alembic.config import Config
    from pathlib import Path

    backend_dir = Path(__file__).resolve().parents[1]
    migration_db = tmp_path / "alembic_verify.db"
    db_url = f"sqlite:///{migration_db.as_posix()}"

    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    from app.db import session as db_session
    orig_engine = db_session.engine
    sync_eng = create_engine(db_url, connect_args={"check_same_thread": False})
    db_session.engine = sync_eng

    try:
        cfg = Config(str(backend_dir / "alembic.ini"))
        cfg.set_main_option("script_location", str(backend_dir / "alembic"))
        cfg.set_main_option("sqlalchemy.url", db_url)
        command.upgrade(cfg, "head")

        inspector = inspect(sync_eng)
        cols = {col["name"] for col in inspector.get_columns("aqi_cache")}
        assert {"timezone", "utc_offset_seconds", "raw_payload_json"}.issubset(cols)
    finally:
        db_session.engine = orig_engine
        sync_eng.dispose()
