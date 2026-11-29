"""Comprehensive tests for authentication, community reports, travel logs, and security hardening."""

from datetime import timedelta
import logging
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from app.core.logging import PrivacyFilter
from app.core.rate_limiter import SlidingWindowRateLimiter
from app.core.security import (
    create_access_token,
    decode_access_token,
    get_password_hash,
    verify_password,
)
from app.main import app
from app.services.open_meteo import open_meteo_service, reset_runtime_caches


SAMPLE_METEO_PAYLOAD = {
    "latitude": 28.625,
    "longitude": 77.25,
    "utc_offset_seconds": 19800,
    "timezone": "Asia/Kolkata",
    "timezone_abbreviation": "IST",
    "elevation": 216.0,
    "current": {
        "time": "2026-11-21T10:00",
        "interval": 3600,
        "pm10": 140.0,
        "pm2_5": 75.0,
        "carbon_monoxide": 800.0,
        "nitrogen_dioxide": 50.0,
        "sulphur_dioxide": 10.0,
        "ozone": 38.0,
        "uv_index": 3.0,
    },
    "hourly": {
        "time": [f"2026-11-21T{h:02d}:00" for h in range(24)],
        "pm10": [140.0] * 24,
        "pm2_5": [75.0] * 24,
        "carbon_monoxide": [800.0] * 24,
        "nitrogen_dioxide": [50.0] * 24,
        "sulphur_dioxide": [10.0] * 24,
        "ozone": [38.0] * 24,
        "uv_index": [3.0] * 24,
    },
}


@pytest.fixture
def isolated_env(tmp_path):
    """Provide an isolated SQLite database and mocked Open-Meteo client per test."""
    from app.db import session as db_session

    orig_engine = db_session.engine
    orig_session_local = db_session.SessionLocal
    orig_async_engine = db_session.async_engine
    orig_async_session_local = db_session.AsyncSessionLocal

    db_path = tmp_path / "auth_comm_test.db"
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
    open_meteo_service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=SAMPLE_METEO_PAYLOAD))
    )

    yield TestClient(app)

    open_meteo_service._client = orig_client
    reset_runtime_caches()
    SlidingWindowRateLimiter.reset_all()
    db_session.engine = orig_engine
    db_session.SessionLocal = orig_session_local
    db_session.async_engine = orig_async_engine
    db_session.AsyncSessionLocal = orig_async_session_local
    sync_eng.dispose()
    async_eng.sync_engine.dispose()


def test_password_hashing_and_jwt_lifecycle():
    """Verify bcrypt password hashing and JWT expiry/tamper rejection."""
    hashed = get_password_hash("StrongPass!2026")
    assert hashed != "StrongPass!2026"
    assert verify_password("StrongPass!2026", hashed) is True
    assert verify_password("WrongPass", hashed) is False
    assert verify_password("anything", "not-a-valid-bcrypt-hash") is False

    token = create_access_token("user-123", extra_claims={"role": "USER"})
    decoded = decode_access_token(token)
    assert decoded is not None
    assert decoded["sub"] == "user-123"
    assert decoded["role"] == "USER"

    expired = create_access_token("user-123", expires_delta=timedelta(seconds=-5))
    assert decode_access_token(expired) is None
    assert decode_access_token("tampered.jwt.token") is None


def test_auth_register_login_me_and_profile_flow(isolated_env):
    """Test full auth registration, case-insensitive login, /me, profile updates, and validation."""
    client = isolated_env

    # Invalid email and invalid sensitivity must return 422
    bad_reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "not-an-email",
            "password": "Password123!",
            "full_name": "Test User",
            "sensitivity_level": "INVALID_TIER",
        },
    )
    assert bad_reg.status_code == 422

    # Valid registration with mixed-case email
    reg_res = client.post(
        "/api/v1/auth/register",
        json={
            "email": "Citizen.One@Example.COM",
            "password": "Password123!",
            "full_name": "Citizen One",
            "sensitivity_level": "asthmatic",
        },
    )
    assert reg_res.status_code == 201
    assert reg_res.headers.get("cache-control") == "no-store"
    token = reg_res.json()["access_token"]

    # Duplicate email (lowercase) must fail with 400
    dup_res = client.post(
        "/api/v1/auth/register",
        json={
            "email": "citizen.one@example.com",
            "password": "Password123!",
            "full_name": "Citizen Dup",
        },
    )
    assert dup_res.status_code == 400

    # Login with wrong password -> 401
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "citizen.one@example.com", "password": "WrongPassword"},
    )
    assert bad_login.status_code == 401

    # Valid login (different case) -> 200
    login_res = client.post(
        "/api/v1/auth/login",
        json={"email": "CITIZEN.ONE@example.com", "password": "Password123!"},
    )
    assert login_res.status_code == 200
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

    # Unauthenticated /me -> 401
    assert client.get("/api/v1/auth/me").status_code == 401

    # Authenticated /me
    me_res = client.get("/api/v1/auth/me", headers=headers)
    assert me_res.status_code == 200
    me_data = me_res.json()
    assert me_data["email"] == "citizen.one@example.com"
    assert me_data["profile"]["sensitivity_level"] == "ASTHMATIC"

    # Update profile with valid and invalid coordinates
    bad_prof = client.put(
        "/api/v1/auth/profile",
        headers=headers,
        json={"home_lat": 120.0},
    )
    assert bad_prof.status_code == 422

    upd_res = client.put(
        "/api/v1/auth/profile",
        headers=headers,
        json={
            "sensitivity_level": "ELDERLY",
            "home_lat": 28.61,
            "home_lon": 77.20,
            "alert_threshold_aqi": 125,
        },
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["sensitivity_level"] == "ELDERLY"
    assert upd_res.json()["alert_threshold_aqi"] == 125

    # Authenticated daily-routine with default NORMAL inherits user's ELDERLY profile
    routine_res = client.post(
        "/api/v1/recommendations/daily-routine",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "latitude": 28.6139,
            "longitude": 77.2090,
            "sensitivity_level": "NORMAL",
            "planned_activities": ["Evening Walk"],
        },
    )
    assert routine_res.status_code == 200
    assert routine_res.json()["sensitivity_level"] == "ELDERLY"


def test_community_reports_privacy_filtering_and_verification(isolated_env):
    """Test coordinate rounding privacy, XSS URL blocking, filtering, and upvote verification."""
    client = isolated_env

    # Reject javascript: image_url
    bad_img = client.post(
        "/api/v1/community/reports",
        json={
            "title": "Smoke plume near industrial park",
            "description": "Thick black smoke",
            "category": "INDUSTRIAL_EMISSION",
            "severity": 4,
            "latitude": 28.613945,
            "longitude": 77.209012,
            "image_url": "javascript:alert(1)",
        },
    )
    assert bad_img.status_code == 422

    # Submit valid report -> coordinates rounded to 3 decimals for privacy
    create_res = client.post(
        "/api/v1/community/reports",
        json={
            "title": "Construction dust cloud",
            "description": "Unpaved road dust",
            "category": "CONSTRUCTION_DUST",
            "severity": 3,
            "latitude": 28.613945,
            "longitude": 77.209012,
            "image_url": "https://example.com/dust.jpg",
        },
    )
    assert create_res.status_code == 201
    created = create_res.json()
    assert created["latitude"] == 28.614
    assert created["longitude"] == 77.209
    assert created["status"] == "PENDING"
    report_id = created["id"]

    # Upvote 4 more times to reach threshold 5 -> VERIFIED
    for _ in range(4):
        up = client.post(f"/api/v1/community/reports/{report_id}/upvote")
        assert up.status_code == 200
    assert up.json()["upvotes_count"] == 5
    assert up.json()["status"] == "VERIFIED"

    # Nonexistent report upvote -> 404
    assert client.post("/api/v1/community/reports/nonexistent-id/upvote").status_code == 404

    # Category & radius filters
    match_res = client.get(
        "/api/v1/community/reports?lat=28.614&lon=77.209&radius_km=5&category=CONSTRUCTION_DUST"
    )
    assert match_res.status_code == 200
    assert match_res.json()["total"] == 1

    far_res = client.get("/api/v1/community/reports?lat=51.5074&lon=-0.1278&radius_km=10")
    assert far_res.status_code == 200
    assert far_res.json()["total"] == 0


def test_travel_logs_crud_validation_and_user_scoping(isolated_env):
    """Test travel log creation, validation, and authenticated user scoping."""
    client = isolated_env

    # Invalid distance <= 0 -> 422
    bad_log = client.post(
        "/api/v1/transport/logs",
        json={"mode": "METRO", "distance_km": -2.0},
    )
    assert bad_log.status_code == 422

    # Register two users and log trips
    u1 = client.post(
        "/api/v1/auth/register",
        json={"email": "commuter1@example.com", "password": "Password123!"},
    ).json()["access_token"]
    u2 = client.post(
        "/api/v1/auth/register",
        json={"email": "commuter2@example.com", "password": "Password123!"},
    ).json()["access_token"]

    res1 = client.post(
        "/api/v1/transport/logs",
        headers={"Authorization": f"Bearer {u1}"},
        json={
            "mode": "metro",
            "origin_name": "Station A",
            "destination_name": "Station B",
            "distance_km": 12.5,
            "duration_minutes": 22.0,
            "co2_emitted_kg": 0.31,
            "co2_saved_kg": 1.81,
        },
    )
    assert res1.status_code == 201 or res1.status_code == 200
    assert res1.json()["mode"] == "METRO"

    # User 2 must not see User 1's private travel logs
    u2_logs = client.get("/api/v1/transport/logs", headers={"Authorization": f"Bearer {u2}"})
    assert u2_logs.status_code == 200
    assert u2_logs.json() == []

    u1_logs = client.get("/api/v1/transport/logs", headers={"Authorization": f"Bearer {u1}"})
    assert u1_logs.status_code == 200
    assert len(u1_logs.json()) == 1


def test_security_headers_privacy_redaction_and_equator_coords(isolated_env):
    """Verify defensive HTTP headers, API key/Bearer log redaction, and 0.0 equator coordinates."""
    client = isolated_env

    root_res = client.get("/")
    assert root_res.status_code == 200
    assert root_res.headers.get("x-content-type-options") == "nosniff"
    assert root_res.headers.get("x-frame-options") == "DENY"
    assert root_res.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert root_res.headers.get("x-permitted-cross-domain-policies") == "none"

    # PrivacyFilter redacts appid and Bearer tokens
    pf = PrivacyFilter()
    rec = logging.LogRecord(
        name="airguard",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Request https://api.example.com?appid=secret_owm_key_123 with Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc",
        args=(),
        exc_info=None,
    )
    pf.filter(rec)
    assert "secret_owm_key_123" not in rec.msg
    assert "eyJhbGciOiJIUzI1NiJ9" not in rec.msg
    assert "[REDACTED_SECRET]" in rec.msg

    # Equator coordinates (0.0, 0.0) must not fall back to Delhi (28.6139, 77.2090)
    chat_res = client.post(
        "/api/v1/assistant/chat",
        json={
            "message": "How is the air?",
            "latitude": 0.0,
            "longitude": 0.0,
            "current_aqi": 40,
            "category": "Good",
        },
    )
    assert chat_res.status_code == 200
    assert "0.0, 0.0" in chat_res.json()["context_used"]["location"]
