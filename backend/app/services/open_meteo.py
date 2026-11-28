"""Open-Meteo and optional OpenWeather Air Quality ingestion service.

Features:
1. Strict atmospheric provenance and source attribution.
2. Zero synthetic data fabrication.
3. Two-tier caching: in-memory L1 + persistent Supabase PostgreSQL (`aqi_cache`) L2.
4. Per-location async request deduplication.
5. Global upstream HTTP 429 rate-limit cooldown with Retry-After support.
6. Optional real OpenWeather Air Pollution API fallback when Open-Meteo is rate-limited.
7. Transparent stale-cache labeling preserving original retrieval timestamps.
8. Graceful degradation when the database is unavailable.
"""

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import UpstreamServiceUnavailableException
from app.core.logging import logger
from app.db import session as db_session
from app.schemas.aqi import (
    CPCBModelProxyResponse,
    CurrentAQIResponse,
    ForecastAQIResponse,
    HourlyForecastItem,
    LocationMetadata,
    PollutantDetail,
    PollutantsCollection,
    ProvenanceMetadata,
    USEPAModelProxyResponse,
    WHOGuidelineBenchmarkItem,
)
from app.services.aqi_persistence import (
    aqi_persistence_service,
    ensure_utc,
    parse_to_utc,
)
from app.services.cpcb_calculator import calculate_cpcb_model_proxy
from app.services.epa_calculator import calculate_epa_model_proxy
from app.services.who_comparator import evaluate_who_benchmarks


# Backward-compatible export for tests and endpoints
_parse_to_utc = parse_to_utc

OPEN_METEO_TEMPORAL_PROCESSING = (
    "Hourly output as provided by Open-Meteo API "
    "(resampled/interpolated from ECMWF CAMS 3-hourly "
    "model grid by upstream provider; exact interpolation "
    "algorithm is not specified by Open-Meteo documentation)."
)

OPENWEATHER_TEMPORAL_PROCESSING = (
    "Hourly concentration output in ug/m3 from OpenWeather Air Pollution API "
    "(fallback provider; UV index unavailable, forecast up to 96h)."
)

STALE_CACHE_WARNING = (
    " IMPORTANT: Previously retrieved upstream model data "
    "is being served from stale cache because the upstream "
    "service is currently unavailable. This is not live data."
)


# ---------------------------------------------------------------------
# AQI category helpers
# ---------------------------------------------------------------------

def get_aqi_category_and_color(aqi: int) -> tuple[str, str, str]:
    """Map AQI value to category, color, and summary."""
    if aqi <= 50:
        return ("Good", "#10b981", "Air quality is satisfactory.")
    elif aqi <= 100:
        return ("Moderate", "#f59e0b", "Air quality is acceptable.")
    elif aqi <= 150:
        return (
            "Unhealthy for Sensitive Groups",
            "#f97316",
            "Sensitive groups may experience health effects.",
        )
    elif aqi <= 200:
        return (
            "Unhealthy",
            "#ef4444",
            "Everyone may experience health effects.",
        )
    elif aqi <= 300:
        return (
            "Very Unhealthy",
            "#8b5cf6",
            "Health alert: high risk for everyone.",
        )
    return (
        "Hazardous",
        "#7f1d1d",
        "Health warning of emergency conditions.",
    )


# ---------------------------------------------------------------------
# L1 cache, locks & global provider cooldown state
# ---------------------------------------------------------------------

# Cache entry:
# {
#     "data": dict,
#     "retrieved_at_utc": datetime,
#     "expires_at_utc": datetime,
#     "fetched_at": str,
# }
_CACHE: Dict[str, Dict[str, Any]] = {}

# One lock per geographic cache key for concurrent request deduplication.
_CACHE_LOCKS: Dict[str, asyncio.Lock] = {}

# Global per-provider monotonic cooldown timestamps (shared across all locations).
_PROVIDER_COOLDOWN_UNTIL: Dict[str, float] = {}

# Avoid unbounded growth of in-memory dictionaries.
MAX_CACHE_ENTRIES = 500


def reset_runtime_caches() -> None:
    """Clear in-memory L1 cache, locks, and provider cooldown state."""
    _CACHE.clear()
    _CACHE_LOCKS.clear()
    _PROVIDER_COOLDOWN_UNTIL.clear()


def get_cache_key(lat: float, lon: float) -> str:
    """Discretize coordinates to approximately 1 km grid cells."""
    return f"{round(lat, 2)}_{round(lon, 2)}"


def _get_location_lock(cache_key: str) -> asyncio.Lock:
    """Return the asynchronous lock for a geographic cache key."""
    if cache_key not in _CACHE_LOCKS:
        _CACHE_LOCKS[cache_key] = asyncio.Lock()
    return _CACHE_LOCKS[cache_key]


def _get_l1_entry(cache_key: str) -> Optional[Dict[str, Any]]:
    """Return an L1 cache entry if available."""
    return _CACHE.get(cache_key)


def _is_entry_fresh(entry: Dict[str, Any], now_dt: Optional[datetime] = None) -> bool:
    """Check whether a cache entry is within its configured TTL."""
    current = now_dt or datetime.now(timezone.utc)
    expires_at = entry.get("expires_at_utc")
    if isinstance(expires_at, datetime):
        return current < ensure_utc(expires_at)
    # Support legacy test-injected entries with float epoch `expires_at`
    legacy_exp = entry.get("expires_at")
    if isinstance(legacy_exp, (int, float)):
        return time.time() < legacy_exp
    return False


def _is_within_stale_window(entry: Dict[str, Any], now_dt: Optional[datetime] = None) -> bool:
    """Check whether an expired cache entry is still within max stale retention."""
    current = now_dt or datetime.now(timezone.utc)
    max_age = max(0, int(settings.AQI_STALE_MAX_AGE_SECONDS))
    retrieved_at = entry.get("retrieved_at_utc")
    if not isinstance(retrieved_at, datetime):
        fetched_str = entry.get("fetched_at")
        if not fetched_str:
            return True
        retrieved_at = parse_to_utc(fetched_str)
    return (current - ensure_utc(retrieved_at)).total_seconds() <= max_age


def _attach_cache_metadata(
    entry: Dict[str, Any],
    cache_status: str,
) -> Dict[str, Any]:
    """Return real upstream data with transparent cache metadata."""
    result = dict(entry["data"])
    result["_airguard_cache_status"] = cache_status
    fetched_at = entry.get("fetched_at")
    if not fetched_at and isinstance(entry.get("retrieved_at_utc"), datetime):
        fetched_at = ensure_utc(entry["retrieved_at_utc"]).strftime("%Y-%m-%dT%H:%M:%SZ")
    result["_airguard_retrieved_at_utc"] = fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return result


def _store_l1_entry(
    cache_key: str,
    data: Dict[str, Any],
    retrieved_at_utc: Optional[datetime] = None,
    expires_at_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Store a cache entry in the in-memory L1 cache with bounded eviction."""
    now_dt = ensure_utc(retrieved_at_utc) if retrieved_at_utc else datetime.now(timezone.utc)
    ttl = max(0, int(settings.AQI_CACHE_TTL_SECONDS))
    exp_dt = ensure_utc(expires_at_utc) if expires_at_utc else (now_dt + timedelta(seconds=ttl))
    fetched_at = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    clean_data = {
        k: v
        for k, v in data.items()
        if k not in ("_airguard_cache_status", "_airguard_retrieved_at_utc")
    }

    entry = {
        "data": clean_data,
        "retrieved_at_utc": now_dt,
        "expires_at_utc": exp_dt,
        "fetched_at": fetched_at,
    }
    _CACHE[cache_key] = entry

    if len(_CACHE) > MAX_CACHE_ENTRIES:
        eval_now = datetime.now(timezone.utc)
        expired_keys = [
            key
            for key, value in _CACHE.items()
            if not _is_entry_fresh(value, eval_now)
        ]
        for key in expired_keys:
            _CACHE.pop(key, None)
            lock = _CACHE_LOCKS.get(key)
            if lock is not None and not lock.locked():
                _CACHE_LOCKS.pop(key, None)

        while len(_CACHE) > MAX_CACHE_ENTRIES:
            oldest_key = next(iter(_CACHE))
            _CACHE.pop(oldest_key, None)
            lock = _CACHE_LOCKS.get(oldest_key)
            if lock is not None and not lock.locked():
                _CACHE_LOCKS.pop(oldest_key, None)

    return entry


def _is_provider_on_cooldown(provider: str) -> bool:
    """Return True if global HTTP 429 cooldown is currently active for `provider`."""
    return time.monotonic() < _PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0)


def _activate_provider_cooldown(provider: str, seconds: int) -> None:
    """Activate global cooldown for an upstream provider."""
    duration = max(1, int(seconds))
    _PROVIDER_COOLDOWN_UNTIL[provider] = time.monotonic() + duration


def _clear_provider_cooldown(provider: str) -> None:
    """Clear cooldown state for an upstream provider after a successful response."""
    _PROVIDER_COOLDOWN_UNTIL.pop(provider, None)


def _parse_retry_after(response: Optional[httpx.Response], default_seconds: int) -> int:
    """Extract numeric Retry-After header seconds bounded to [1, 3600]."""
    if response is None:
        return default_seconds
    raw_header = response.headers.get("Retry-After")
    if not raw_header:
        return default_seconds
    try:
        parsed = int(float(raw_header.strip()))
        return max(1, min(parsed, 3600))
    except (ValueError, TypeError):
        return default_seconds


# ---------------------------------------------------------------------
# Parsing & provenance helpers
# ---------------------------------------------------------------------

def _get_non_negative_float(value: Any) -> Optional[float]:
    """Convert upstream values to finite, non-negative floats."""
    if value is None:
        return None
    try:
        parsed_value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(parsed_value):
        return None
    return max(0.0, parsed_value)


def _get_retrieval_timestamp(raw_data: Dict[str, Any]) -> str:
    """Return the actual original upstream retrieval timestamp."""
    return raw_data.get(
        "_airguard_retrieved_at_utc",
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _get_provider_meta(raw_data: Dict[str, Any]) -> Dict[str, Any]:
    """Return accurate provenance metadata for the actual upstream source."""
    meta = raw_data.get("_airguard_provider_meta")
    if isinstance(meta, dict) and meta.get("source_provider"):
        return {
            "source_provider": str(meta.get("source_provider")),
            "native_atmospheric_model": str(
                meta.get("native_atmospheric_model") or "Atmospheric Composition Model"
            ),
            "native_spatial_resolution": str(
                meta.get("native_spatial_resolution") or "Model grid"
            ),
            "native_temporal_resolution": str(
                meta.get("native_temporal_resolution") or "Hourly"
            ),
            "temporal_processing": str(
                meta.get("temporal_processing") or OPEN_METEO_TEMPORAL_PROCESSING
            ),
            "is_ground_observation": bool(meta.get("is_ground_observation", False)),
        }
    return {
        "source_provider": "Open-Meteo Air Quality API",
        "native_atmospheric_model": "ECMWF CAMS Global (IFS-AER)",
        "native_spatial_resolution": "0.4° (~45 km)",
        "native_temporal_resolution": "3-hourly",
        "temporal_processing": OPEN_METEO_TEMPORAL_PROCESSING,
        "is_ground_observation": False,
    }


def _get_cache_status(raw_data: Dict[str, Any]) -> tuple[str, bool]:
    """Map internal cache status flag to public `(cache_status, is_stale)`."""
    status = raw_data.get("_airguard_cache_status")
    if status in ("stale", "stale_cache"):
        return ("stale_cache", True)
    if status in ("fresh", "fresh_cache"):
        return ("fresh_cache", False)
    return ("live", False)


def _get_temporal_processing(raw_data: Dict[str, Any]) -> str:
    """Describe model temporal processing and transparent cache status."""
    description = _get_provider_meta(raw_data)["temporal_processing"]
    _, is_stale = _get_cache_status(raw_data)
    if is_stale:
        description += STALE_CACHE_WARNING
    return description


# ---------------------------------------------------------------------
# Open-Meteo & Fallback Air Quality Service
# ---------------------------------------------------------------------

class OpenMeteoService:

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.base_url = settings.OPEN_METEO_BASE_URL
        self._client = client

    async def _http_get_json(
        self,
        url: str,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Execute an HTTP GET request and parse JSON payload."""
        active_client = client_override or self._client
        if active_client:
            response = await active_client.get(url, timeout=15.0)
            response.raise_for_status()
            return response.json()

        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.json()

    async def _fetch_from_upstream(
        self,
        url: str,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Fetch real atmospheric data from Open-Meteo."""
        return await self._http_get_json(url, client_override=client_override)

    async def _fetch_from_openweather(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch real air quality data from OpenWeather Air Pollution API.

        Returns None cleanly when OPENWEATHER_API_KEY is not configured.
        Never logs the API key or fabricates missing measurements.
        """
        api_key = (settings.OPENWEATHER_API_KEY or "").strip()
        if not api_key:
            return None

        if _is_provider_on_cooldown("openweather"):
            logger.warning("OpenWeather Air Pollution API cooldown active; skipping fallback call.")
            return None

        base = settings.OPENWEATHER_AIR_POLLUTION_URL.rstrip("/")
        current_url = f"{base}?lat={lat}&lon={lon}&appid={api_key}"
        forecast_url = f"{base}/forecast?lat={lat}&lon={lon}&appid={api_key}"

        try:
            current_task = self._http_get_json(current_url, client_override=client_override)
            forecast_task = self._http_get_json(forecast_url, client_override=client_override)
            current_res, forecast_res = await asyncio.gather(
                current_task,
                forecast_task,
                return_exceptions=True,
            )
        except Exception as exc:
            logger.error(f"OpenWeather fallback request failed ({type(exc).__name__}).")
            return None

        if isinstance(current_res, httpx.HTTPStatusError):
            status_code = current_res.response.status_code
            if status_code == 429:
                cooldown = _parse_retry_after(
                    current_res.response,
                    settings.OPEN_METEO_RATE_LIMIT_COOLDOWN_SECONDS,
                )
                _activate_provider_cooldown("openweather", cooldown)
                logger.warning(f"OpenWeather returned HTTP 429. Cooldown activated for {cooldown}s.")
            else:
                logger.error(f"OpenWeather current endpoint returned HTTP {status_code}.")
            return None
        if isinstance(current_res, Exception):
            logger.error(f"OpenWeather current endpoint failed ({type(current_res).__name__}).")
            return None

        if not isinstance(current_res, dict):
            logger.error("OpenWeather returned invalid non-dict JSON.")
            return None

        current_list = current_res.get("list") or []
        if not current_list or not isinstance(current_list[0], dict):
            logger.error("OpenWeather returned no current air pollution readings.")
            return None

        current_item = current_list[0]
        components = current_item.get("components")
        if not isinstance(components, dict):
            logger.error("OpenWeather current item missing components.")
            return None

        coord = current_res.get("coord")
        ow_lat = lat
        ow_lon = lon
        if isinstance(coord, dict):
            if coord.get("lat") is not None:
                ow_lat = float(coord["lat"])
            if coord.get("lon") is not None:
                ow_lon = float(coord["lon"])
        elif isinstance(coord, list) and len(coord) >= 2:
            # OpenWeather forecast sometimes uses [lon, lat] or [lat, lon]
            ow_lon = float(coord[0])
            ow_lat = float(coord[1])

        dt_raw = current_item.get("dt")
        current_time_iso: Optional[str] = None
        if dt_raw is not None:
            try:
                current_time_iso = datetime.fromtimestamp(
                    int(dt_raw), tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError, OSError):
                current_time_iso = None

        hourly_times: List[str] = []
        hourly_pm25: List[Optional[float]] = []
        hourly_pm10: List[Optional[float]] = []
        hourly_no2: List[Optional[float]] = []

        if isinstance(forecast_res, httpx.HTTPStatusError):
            logger.warning(
                f"OpenWeather forecast endpoint returned HTTP {forecast_res.response.status_code}; "
                "proceeding with current observations only."
            )
        elif isinstance(forecast_res, Exception):
            logger.warning(
                f"OpenWeather forecast endpoint failed ({type(forecast_res).__name__}); "
                "proceeding with current observations only."
            )
        elif isinstance(forecast_res, dict):
            forecast_list = forecast_res.get("list") or []
            for entry in forecast_list[:24]:
                if not isinstance(entry, dict):
                    continue
                f_dt = entry.get("dt")
                if f_dt is None:
                    continue
                try:
                    f_iso = datetime.fromtimestamp(
                        int(f_dt), tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                except (TypeError, ValueError, OSError):
                    continue
                f_comp = entry.get("components") or {}
                hourly_times.append(f_iso)
                hourly_pm25.append(_get_non_negative_float(f_comp.get("pm2_5")))
                hourly_pm10.append(_get_non_negative_float(f_comp.get("pm10")))
                hourly_no2.append(_get_non_negative_float(f_comp.get("no2")))

        _clear_provider_cooldown("openweather")

        # OpenWeather Air Pollution API returns all concentrations in ug/m3 (including CO).
        return {
            "latitude": ow_lat,
            "longitude": ow_lon,
            "timezone": "UTC",
            "utc_offset_seconds": 0,
            "current": {
                "time": current_time_iso,
                "pm2_5": _get_non_negative_float(components.get("pm2_5")),
                "pm10": _get_non_negative_float(components.get("pm10")),
                "nitrogen_dioxide": _get_non_negative_float(components.get("no2")),
                "sulphur_dioxide": _get_non_negative_float(components.get("so2")),
                "ozone": _get_non_negative_float(components.get("o3")),
                "carbon_monoxide": _get_non_negative_float(components.get("co")),
                "ammonia": _get_non_negative_float(components.get("nh3")),
                "uv_index": None,
            },
            "hourly": {
                "time": hourly_times,
                "pm2_5": hourly_pm25,
                "pm10": hourly_pm10,
                "nitrogen_dioxide": hourly_no2,
            },
            "_airguard_provider_meta": {
                "source_provider": "OpenWeather Air Pollution API",
                "native_atmospheric_model": "OpenWeather Atmospheric Pollution Model (CAMS)",
                "native_spatial_resolution": "Global grid (~11-40 km)",
                "native_temporal_resolution": "Hourly",
                "temporal_processing": OPENWEATHER_TEMPORAL_PROCESSING,
                "is_ground_observation": False,
            },
        }

    async def _read_l2_cache(
        self,
        cache_key: str,
        db: Optional[AsyncSession] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read persistent AQI cache from PostgreSQL/SQLite, degrading gracefully on DB errors."""
        try:
            if db is not None:
                return await aqi_persistence_service.get_cached_air_quality(db, cache_key)
            async with db_session.AsyncSessionLocal() as session:
                return await aqi_persistence_service.get_cached_air_quality(session, cache_key)
        except Exception as exc:
            if db is not None:
                try:
                    await db.rollback()
                except Exception:
                    pass
            logger.warning(f"Persistent L2 AQI cache read failed for {cache_key}: {exc}")
            return None

    async def _write_l2_cache(
        self,
        cache_key: str,
        lat: float,
        lon: float,
        entry: Dict[str, Any],
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Persist fresh atmospheric data to `aqi_cache`, degrading gracefully on DB errors."""
        try:
            live_payload = _attach_cache_metadata(entry, "live")
            current_dto = self._build_current_aqi_response(lat, lon, live_payload)
            forecast_dto = self._build_forecast_response(lat, lon, live_payload)
            retrieved_dt = entry["retrieved_at_utc"]
            expires_dt = entry["expires_at_utc"]

            if db is not None:
                await aqi_persistence_service.upsert_cached_air_quality(
                    session=db,
                    location_key=cache_key,
                    raw_data=entry["data"],
                    current_dto=current_dto,
                    forecast_items=forecast_dto.forecast_series,
                    retrieved_at_utc=retrieved_dt,
                    expires_at_utc=expires_dt,
                )
            else:
                async with db_session.AsyncSessionLocal() as session:
                    await aqi_persistence_service.upsert_cached_air_quality(
                        session=session,
                        location_key=cache_key,
                        raw_data=entry["data"],
                        current_dto=current_dto,
                        forecast_items=forecast_dto.forecast_series,
                        retrieved_at_utc=retrieved_dt,
                        expires_at_utc=expires_dt,
                    )
        except Exception as exc:
            if db is not None:
                try:
                    await db.rollback()
                except Exception:
                    pass
            logger.warning(f"Persistent L2 AQI cache write failed for {cache_key}: {exc}")

    @staticmethod
    def _select_newest_entry(
        l1_entry: Optional[Dict[str, Any]],
        l2_entry: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Return whichever cached entry has the most recent original retrieval timestamp."""
        if l1_entry is None:
            return l2_entry
        if l2_entry is None:
            return l1_entry
        l1_dt = l1_entry.get("retrieved_at_utc")
        l2_dt = l2_entry.get("retrieved_at_utc")
        if not isinstance(l1_dt, datetime):
            return l2_entry
        if not isinstance(l2_dt, datetime):
            return l1_entry
        return l2_entry if ensure_utc(l2_dt) > ensure_utc(l1_dt) else l1_entry

    async def get_raw_air_quality(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Fetch atmospheric data with two-tier caching, deduplication, cooldown, and fallback.

        Resolution order:
        1. L1 fresh in-memory cache
        2. Per-location lock deduplication
        3. L2 fresh PostgreSQL (`aqi_cache`) cache (survives restarts)
        4. Open-Meteo primary upstream (unless global 429 cooldown is active)
        5. Optional OpenWeather Air Pollution API fallback (if key configured)
        6. Stale L1/L2 cached data within max stale retention (marked `stale_cache`)
        7. HTTP 503 UpstreamServiceUnavailableException (zero synthetic data)
        """
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError(f"Invalid geographical coordinates: lat={lat}, lon={lon}")

        cache_key = get_cache_key(lat, lon)
        now_dt = datetime.now(timezone.utc)

        # 1. Fast L1 fresh cache check before acquiring lock.
        l1_entry = _get_l1_entry(cache_key)
        if l1_entry and _is_entry_fresh(l1_entry, now_dt):
            logger.info(f"Serving fresh L1 AQI cache for ({lat}, {lon}).")
            return _attach_cache_metadata(l1_entry, "fresh_cache")

        # 2. Deduplicate simultaneous requests for the same location.
        lock = _get_location_lock(cache_key)
        async with lock:
            now_dt = datetime.now(timezone.utc)

            # Re-check L1 in case another coroutine populated it while waiting.
            l1_entry = _get_l1_entry(cache_key)
            if l1_entry and _is_entry_fresh(l1_entry, now_dt):
                logger.info(f"Serving deduplicated L1 AQI cache for ({lat}, {lon}).")
                return _attach_cache_metadata(l1_entry, "fresh_cache")

            # 3. Check persistent L2 PostgreSQL cache (handles restarts / cold workers).
            l2_entry = await self._read_l2_cache(cache_key, db=db)
            if l2_entry and _is_entry_fresh(l2_entry, now_dt):
                hydrated = _store_l1_entry(
                    cache_key,
                    l2_entry["data"],
                    retrieved_at_utc=l2_entry["retrieved_at_utc"],
                    expires_at_utc=l2_entry["expires_at_utc"],
                )
                logger.info(f"Serving fresh persistent L2 AQI cache for ({lat}, {lon}).")
                return _attach_cache_metadata(hydrated, "fresh_cache")

            best_stale_entry = self._select_newest_entry(l1_entry, l2_entry)

            # 4. Attempt primary upstream Open-Meteo if not in global 429 cooldown.
            open_meteo_cooldown_active = _is_provider_on_cooldown("open_meteo")
            open_meteo_rate_limited = open_meteo_cooldown_active

            if not open_meteo_cooldown_active:
                url = (
                    f"{self.base_url}?latitude={lat}&longitude={lon}"
                    "&current=pm10,pm2_5,carbon_monoxide,nitrogen_dioxide,"
                    "sulphur_dioxide,ozone,uv_index"
                    "&hourly=pm10,pm2_5,carbon_monoxide,nitrogen_dioxide,"
                    "sulphur_dioxide,ozone,uv_index"
                    "&timezone=UTC"
                )
                try:
                    data = await self._fetch_from_upstream(
                        url,
                        client_override=client_override,
                    )
                    if not isinstance(data, dict):
                        raise ValueError("Open-Meteo returned an invalid response.")

                    _clear_provider_cooldown("open_meteo")
                    entry = _store_l1_entry(cache_key, data)
                    await self._write_l2_cache(cache_key, lat, lon, entry, db=db)
                    logger.info(f"Successfully retrieved CAMS data from Open-Meteo for ({lat}, {lon}).")
                    return _attach_cache_metadata(entry, "live")

                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code == 429:
                        open_meteo_rate_limited = True
                        cooldown = _parse_retry_after(
                            exc.response,
                            settings.OPEN_METEO_RATE_LIMIT_COOLDOWN_SECONDS,
                        )
                        _activate_provider_cooldown("open_meteo", cooldown)
                        logger.warning(
                            f"Open-Meteo returned HTTP 429. Global cooldown activated for {cooldown} seconds."
                        )
                    else:
                        logger.error(f"Open-Meteo HTTP error: {status_code}.")

                except Exception as exc:
                    logger.error(
                        f"Open-Meteo upstream API failure ({exc}). Zero fabrication policy enforced."
                    )
            else:
                logger.warning(
                    f"Open-Meteo global rate-limit cooldown active; skipping upstream call for ({lat}, {lon})."
                )

            # 5. Optional real fallback provider (OpenWeather Air Pollution API).
            ow_data = await self._fetch_from_openweather(
                lat=lat,
                lon=lon,
                client_override=client_override,
            )
            if ow_data is not None:
                entry = _store_l1_entry(cache_key, ow_data)
                await self._write_l2_cache(cache_key, lat, lon, entry, db=db)
                logger.info(
                    f"Serving real fallback atmospheric data from OpenWeather for ({lat}, {lon})."
                )
                return _attach_cache_metadata(entry, "live")

            # 6. Stale persistent cache fallback (never labeled as live data).
            if best_stale_entry and _is_within_stale_window(best_stale_entry, now_dt):
                # Keep stale entry in L1 (still marked expired) to avoid repeated DB queries while upstream is down
                if best_stale_entry is l2_entry:
                    best_stale_entry = _store_l1_entry(
                        cache_key,
                        best_stale_entry["data"],
                        retrieved_at_utc=best_stale_entry["retrieved_at_utc"],
                        expires_at_utc=best_stale_entry["expires_at_utc"],
                    )
                logger.warning(
                    f"Serving previously retrieved atmospheric data from stale cache for ({lat}, {lon})."
                )
                return _attach_cache_metadata(best_stale_entry, "stale_cache")

            # 7. Zero-fabrication failure when no live provider or usable cache exists.
            if open_meteo_rate_limited:
                raise UpstreamServiceUnavailableException(
                    detail=(
                        "Open-Meteo rate limit is active. "
                        "No cached atmospheric data is available yet. "
                        "No synthetic data generated. Please retry later."
                    )
                )

            raise UpstreamServiceUnavailableException(
                detail=(
                    "Open-Meteo atmospheric composition service "
                    "is temporarily unavailable. No synthetic "
                    "data generated."
                )
            )

    # -----------------------------------------------------------------
    # Current AQI
    # -----------------------------------------------------------------

    def _build_current_aqi_response(
        self,
        lat: float,
        lon: float,
        raw_data: Dict[str, Any],
    ) -> CurrentAQIResponse:
        """Transform a normalized payload dict into CurrentAQIResponse."""
        current = raw_data.get("current") or {}
        tz_name = raw_data.get("timezone", "UTC")
        utc_offset_sec = int(raw_data.get("utc_offset_seconds", 0))
        tz_local = timezone(timedelta(seconds=utc_offset_sec))

        grid_lat = float(raw_data.get("latitude", lat))
        grid_lon = float(raw_data.get("longitude", lon))

        pm2_5_val = _get_non_negative_float(current.get("pm2_5"))
        pm10_val = _get_non_negative_float(current.get("pm10"))
        no2_val = _get_non_negative_float(current.get("nitrogen_dioxide"))
        so2_val = _get_non_negative_float(current.get("sulphur_dioxide"))
        o3_val = _get_non_negative_float(current.get("ozone"))
        raw_co = _get_non_negative_float(current.get("carbon_monoxide"))
        nh3_val = _get_non_negative_float(current.get("ammonia"))
        uv_val = _get_non_negative_float(current.get("uv_index"))

        # Upstream CO is in ug/m3; convert to mg/m3 for CPCB/EPA/WHO calculations.
        co_mg = round(raw_co / 1000.0, 2) if raw_co is not None else None

        cpcb_result = calculate_cpcb_model_proxy(
            pm2_5=pm2_5_val,
            pm10=pm10_val,
            no2=no2_val,
            so2=so2_val,
            co=co_mg,
            o3=o3_val,
            nh3=nh3_val,
        )

        epa_result = calculate_epa_model_proxy(
            pm2_5=pm2_5_val,
            pm10=pm10_val,
            no2=no2_val,
            so2=so2_val,
            co=co_mg,
            o3=o3_val,
        )

        who_benchmarks = evaluate_who_benchmarks(
            {
                "pm2_5": pm2_5_val,
                "pm10": pm10_val,
                "no2": no2_val,
                "so2": so2_val,
                "co": co_mg,
                "o3": o3_val,
            }
        )

        dt_utc = _parse_to_utc(current.get("time"))
        dt_local = dt_utc.astimezone(tz_local)
        model_valid_utc_str = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        model_valid_local_str = dt_local.isoformat()
        retrieved_at = _get_retrieval_timestamp(raw_data)

        provider_meta = _get_provider_meta(raw_data)
        cache_status, is_stale = _get_cache_status(raw_data)

        provenance = ProvenanceMetadata(
            source_provider=provider_meta["source_provider"],
            native_atmospheric_model=provider_meta["native_atmospheric_model"],
            native_spatial_resolution=provider_meta["native_spatial_resolution"],
            native_temporal_resolution=provider_meta["native_temporal_resolution"],
            temporal_processing=_get_temporal_processing(raw_data),
            data_provenance="MODEL_ANALYSIS",
            is_ground_observation=provider_meta["is_ground_observation"],
            model_cycle_utc=None,
            model_valid_utc=model_valid_utc_str,
            model_valid_local=model_valid_local_str,
            retrieved_at_utc=retrieved_at,
            is_stale=is_stale,
            cache_status=cache_status,
        )

        pollutants_coll = PollutantsCollection(
            pm2_5=PollutantDetail(concentration=pm2_5_val, unit="µg/m³"),
            pm10=PollutantDetail(concentration=pm10_val, unit="µg/m³"),
            no2=PollutantDetail(concentration=no2_val, unit="µg/m³"),
            o3=PollutantDetail(concentration=o3_val, unit="µg/m³"),
            so2=PollutantDetail(concentration=so2_val, unit="µg/m³"),
            co=PollutantDetail(concentration=co_mg, unit="mg/m³"),
            nh3=PollutantDetail(concentration=nh3_val, unit="µg/m³"),
            pb=PollutantDetail(concentration=None, unit="µg/m³"),
            uv_index=PollutantDetail(concentration=uv_val, unit="index"),
        )

        return CurrentAQIResponse(
            location=LocationMetadata(
                latitude=lat,
                longitude=lon,
                grid_latitude=grid_lat,
                grid_longitude=grid_lon,
                timezone=tz_name,
            ),
            cpcb_model_proxy=CPCBModelProxyResponse(**cpcb_result),
            us_epa_model_proxy=USEPAModelProxyResponse(**epa_result),
            pollutants=pollutants_coll,
            who_guideline_benchmark=[
                WHOGuidelineBenchmarkItem(**item) for item in who_benchmarks
            ],
            provenance=provenance,
        )

    async def get_current_aqi(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
        db: Optional[AsyncSession] = None,
    ) -> CurrentAQIResponse:
        """Parse current model data, proxy indices, and WHO benchmarks."""
        raw_data = await self.get_raw_air_quality(
            lat,
            lon,
            client_override=client_override,
            db=db,
        )
        return self._build_current_aqi_response(lat, lon, raw_data)

    # -----------------------------------------------------------------
    # AQI Forecast
    # -----------------------------------------------------------------

    def _build_forecast_response(
        self,
        lat: float,
        lon: float,
        raw_data: Dict[str, Any],
    ) -> ForecastAQIResponse:
        """Transform a normalized payload dict into ForecastAQIResponse."""
        hourly = raw_data.get("hourly") or {}
        times = (hourly.get("time") or [])[:24]
        pm2_5_series = hourly.get("pm2_5") or []
        pm10_series = hourly.get("pm10") or []
        no2_series = hourly.get("nitrogen_dioxide") or []

        tz_name = raw_data.get("timezone", "UTC")
        utc_offset_sec = int(raw_data.get("utc_offset_seconds", 0))
        tz_local = timezone(timedelta(seconds=utc_offset_sec))

        grid_lat = float(raw_data.get("latitude", lat))
        grid_lon = float(raw_data.get("longitude", lon))

        forecast_items: List[HourlyForecastItem] = []
        for i, t_str in enumerate(times):
            p25 = _get_non_negative_float(
                pm2_5_series[i] if i < len(pm2_5_series) else None
            )
            p10 = _get_non_negative_float(
                pm10_series[i] if i < len(pm10_series) else None
            )
            no2 = _get_non_negative_float(
                no2_series[i] if i < len(no2_series) else None
            )

            try:
                dt_step_utc = _parse_to_utc(t_str)
                step_utc_str = dt_step_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                step_local_str = dt_step_utc.astimezone(tz_local).isoformat()
            except (ValueError, TypeError, AttributeError):
                logger.warning(f"Invalid hourly forecast timestamp at index {i}: {t_str}")
                step_utc_str = str(t_str)
                step_local_str = str(t_str)

            cpcb_proxy = calculate_cpcb_model_proxy(pm2_5=p25, pm10=p10, no2=no2)
            epa_proxy = calculate_epa_model_proxy(pm2_5=p25, pm10=p10, no2=no2)

            forecast_items.append(
                HourlyForecastItem(
                    time_utc=step_utc_str,
                    time_local=step_local_str,
                    cpcb_proxy_index=cpcb_proxy.get("proxy_index"),
                    us_proxy_index=epa_proxy.get("proxy_index"),
                    pm2_5=p25,
                    pm10=p10,
                    category=cpcb_proxy.get("category"),
                )
            )

        first_utc = (
            forecast_items[0].time_utc
            if forecast_items
            else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        first_local = (
            forecast_items[0].time_local
            if forecast_items
            else datetime.now(tz_local).isoformat()
        )
        retrieved_at = _get_retrieval_timestamp(raw_data)

        provider_meta = _get_provider_meta(raw_data)
        cache_status, is_stale = _get_cache_status(raw_data)

        provenance = ProvenanceMetadata(
            source_provider=provider_meta["source_provider"],
            native_atmospheric_model=provider_meta["native_atmospheric_model"],
            native_spatial_resolution=provider_meta["native_spatial_resolution"],
            native_temporal_resolution=provider_meta["native_temporal_resolution"],
            temporal_processing=_get_temporal_processing(raw_data),
            data_provenance="MODEL_FORECAST",
            is_ground_observation=provider_meta["is_ground_observation"],
            model_cycle_utc=None,
            model_valid_utc=first_utc,
            model_valid_local=first_local,
            retrieved_at_utc=retrieved_at,
            is_stale=is_stale,
            cache_status=cache_status,
        )

        return ForecastAQIResponse(
            location=LocationMetadata(
                latitude=lat,
                longitude=lon,
                grid_latitude=grid_lat,
                grid_longitude=grid_lon,
                timezone=tz_name,
            ),
            provenance=provenance,
            forecast_series=forecast_items,
        )

    async def get_forecast(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
        db: Optional[AsyncSession] = None,
    ) -> ForecastAQIResponse:
        """Parse 24-hour model predictions using actual hourly data."""
        raw_data = await self.get_raw_air_quality(
            lat,
            lon,
            client_override=client_override,
            db=db,
        )
        return self._build_forecast_response(lat, lon, raw_data)


# ---------------------------------------------------------------------
# Shared application service
# ---------------------------------------------------------------------

open_meteo_service = OpenMeteoService()
