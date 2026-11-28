

"""Open-Meteo Air Quality ingestion and atmospheric model metadata service.

Features:
1. Strict ECMWF CAMS Global provenance.
2. Zero synthetic data fabrication.
3. Fresh and stale cache support.
4. Per-location request deduplication.
5. HTTP 429 rate-limit cooldown.
6. Accurate original retrieval timestamps.
7. UTC and local timestamp handling.
"""

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.core.exceptions import UpstreamServiceUnavailableException
from app.core.logging import logger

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

from app.services.cpcb_calculator import calculate_cpcb_model_proxy
from app.services.epa_calculator import calculate_epa_model_proxy
from app.services.who_comparator import evaluate_who_benchmarks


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
# Cache configuration
# ---------------------------------------------------------------------

# Cache entry:
# {
#     "data": dict,
#     "expires_at": float,
#     "fetched_at": str
# }

_CACHE: Dict[str, Dict[str, Any]] = {}

# One lock per geographic cache key.
_CACHE_LOCKS: Dict[str, asyncio.Lock] = {}

# Prevent repeated requests during upstream rate limiting.
_RATE_LIMIT_UNTIL: Dict[str, float] = {}

RATE_LIMIT_COOLDOWN_SECONDS = 60

# Avoid unbounded growth of in-memory dictionaries.
MAX_CACHE_ENTRIES = 500


def get_cache_key(lat: float, lon: float) -> str:
    """Discretize coordinates to approximately 1 km grid cells."""

    return f"{round(lat, 2)}_{round(lon, 2)}"


def _get_location_lock(cache_key: str) -> asyncio.Lock:
    """Return the asynchronous lock for a geographic cache key."""

    if cache_key not in _CACHE_LOCKS:
        _CACHE_LOCKS[cache_key] = asyncio.Lock()

    return _CACHE_LOCKS[cache_key]


def _get_cache_entry(cache_key: str) -> Optional[Dict[str, Any]]:
    """Return a cache entry if available."""

    return _CACHE.get(cache_key)


def _is_cache_fresh(entry: Dict[str, Any]) -> bool:
    """Check whether a cache entry is within its configured TTL."""

    return time.time() < entry["expires_at"]


def _attach_cache_metadata(
    entry: Dict[str, Any],
    cache_status: str,
) -> Dict[str, Any]:
    """Return real upstream data with transparent cache metadata."""

    result = dict(entry["data"])

    result["_airguard_cache_status"] = cache_status

    # Preserve the original retrieval timestamp.
    result["_airguard_retrieved_at_utc"] = entry["fetched_at"]

    return result


def _store_cache(
    cache_key: str,
    data: Dict[str, Any],
) -> Dict[str, Any]:
    """Store successfully retrieved upstream data."""

    now = time.time()

    fetched_at = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    ttl = max(
        0,
        int(settings.AQI_CACHE_TTL_SECONDS),
    )

    entry = {
        "data": data,
        "expires_at": now + ttl,
        "fetched_at": fetched_at,
    }

    _CACHE[cache_key] = entry

    # Remove expired entries if the cache becomes too large.
    if len(_CACHE) > MAX_CACHE_ENTRIES:
        expired_keys = [
            key
            for key, value in _CACHE.items()
            if now >= value["expires_at"]
        ]

        for key in expired_keys:
            _CACHE.pop(key, None)

            _RATE_LIMIT_UNTIL.pop(key, None)

        # If still too large, remove the oldest entries.
        while len(_CACHE) > MAX_CACHE_ENTRIES:
            oldest_key = next(iter(_CACHE))
            _CACHE.pop(oldest_key, None)
            _RATE_LIMIT_UNTIL.pop(oldest_key, None)

    return _attach_cache_metadata(entry, "fresh")


# ---------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------

def _parse_to_utc(raw_time: Optional[str]) -> datetime:
    """Parse an ISO 8601 timestamp into timezone-aware UTC."""

    if not raw_time:
        return datetime.now(timezone.utc)

    clean_str = (
        raw_time.replace("Z", "+00:00")
        if raw_time.endswith("Z")
        else raw_time
    )

    parsed = datetime.fromisoformat(clean_str)

    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)

    return parsed.replace(tzinfo=timezone.utc)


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


def _get_temporal_processing(raw_data: Dict[str, Any]) -> str:
    """Describe model temporal processing and cache status."""

    description = (
        "Hourly output as provided by Open-Meteo API "
        "(resampled/interpolated from ECMWF CAMS 3-hourly "
        "model grid by upstream provider; exact interpolation "
        "algorithm is not specified by Open-Meteo documentation)."
    )

    if raw_data.get("_airguard_cache_status") == "stale":
        description += (
            " IMPORTANT: Previously retrieved upstream model data "
            "is being served from stale cache because the upstream "
            "service is currently unavailable. This is not live data."
        )

    return description


# ---------------------------------------------------------------------
# Open-Meteo service
# ---------------------------------------------------------------------

class OpenMeteoService:

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.base_url = settings.OPEN_METEO_BASE_URL
        self._client = client

    async def _fetch_from_upstream(
        self,
        url: str,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Fetch real atmospheric data from Open-Meteo."""

        active_client = client_override or self._client

        if active_client:
            response = await active_client.get(
                url,
                timeout=15.0,
            )

            response.raise_for_status()

            return response.json()

        async with httpx.AsyncClient(
            timeout=15.0,
        ) as client:

            response = await client.get(url)

            response.raise_for_status()

            return response.json()

    async def get_raw_air_quality(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Fetch atmospheric data with caching and rate-limit protection.

        Behaviour:
        - Fresh cache: Return immediately.
        - Concurrent requests: Share one upstream request.
        - HTTP 429: Activate cooldown.
        - Upstream failure: Use previously retrieved stale data.
        - No cached data: Raise an upstream exception.

        Never generates synthetic atmospheric data.
        """

        if not (
            -90.0 <= lat <= 90.0
            and -180.0 <= lon <= 180.0
        ):
            raise ValueError(
                f"Invalid geographical coordinates: lat={lat}, lon={lon}"
            )

        cache_key = get_cache_key(lat, lon)

        # 1. Check fresh cache before acquiring a lock.
        entry = _get_cache_entry(cache_key)

        if entry and _is_cache_fresh(entry):
            logger.info(
                f"Serving fresh AQI cache for ({lat}, {lon})."
            )

            return _attach_cache_metadata(entry, "fresh")

        # 2. Deduplicate simultaneous requests for the same location.
        lock = _get_location_lock(cache_key)

        async with lock:

            # Another request may have populated the cache while
            # this request was waiting for the lock.
            entry = _get_cache_entry(cache_key)

            if entry and _is_cache_fresh(entry):
                logger.info(
                    f"Serving deduplicated AQI cache for ({lat}, {lon})."
                )

                return _attach_cache_metadata(entry, "fresh")

            # 3. Check whether the upstream rate-limit cooldown is active.
            cooldown_until = _RATE_LIMIT_UNTIL.get(cache_key, 0)

            if time.monotonic() < cooldown_until:

                if entry:
                    logger.warning(
                        "Open-Meteo rate-limit cooldown active. "
                        f"Serving stale cache for ({lat}, {lon})."
                    )

                    return _attach_cache_metadata(entry, "stale")

                raise UpstreamServiceUnavailableException(
                    detail=(
                        "Open-Meteo rate limit is active. "
                        "No cached atmospheric data is available yet. "
                        "Please retry later."
                    )
                )

            # 4. Build upstream request.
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
                    raise ValueError(
                        "Open-Meteo returned an invalid response."
                    )

                # Clear rate-limit state after successful retrieval.
                _RATE_LIMIT_UNTIL.pop(cache_key, None)

                logger.info(
                    f"Successfully retrieved CAMS data for ({lat}, {lon})."
                )

                return _store_cache(cache_key, data)

            except httpx.HTTPStatusError as exc:

                status_code = exc.response.status_code

                if status_code == 429:

                    _RATE_LIMIT_UNTIL[cache_key] = (
                        time.monotonic()
                        + RATE_LIMIT_COOLDOWN_SECONDS
                    )

                    logger.warning(
                        "Open-Meteo returned HTTP 429. "
                        f"Cooldown activated for "
                        f"{RATE_LIMIT_COOLDOWN_SECONDS} seconds."
                    )

                else:
                    logger.error(
                        f"Open-Meteo HTTP error: {status_code}."
                    )

                if entry:
                    logger.warning(
                        "Serving previously retrieved atmospheric data "
                        f"from stale cache for ({lat}, {lon})."
                    )

                    return _attach_cache_metadata(entry, "stale")

                logger.error(
                    f"Open-Meteo upstream failure: {exc}. "
                    "Zero fabrication policy enforced."
                )

                raise UpstreamServiceUnavailableException(
                    detail=(
                        "Open-Meteo atmospheric composition service "
                        "is temporarily unavailable. No synthetic "
                        "data generated."
                    )
                ) from exc

            except Exception as exc:

                logger.error(
                    f"Open-Meteo upstream API failure ({exc}). "
                    "Zero fabrication policy enforced."
                )

                if entry:
                    logger.warning(
                        "Serving previously retrieved atmospheric data "
                        f"from stale cache for ({lat}, {lon})."
                    )

                    return _attach_cache_metadata(entry, "stale")

                raise UpstreamServiceUnavailableException(
                    detail=(
                        "Open-Meteo atmospheric composition service "
                        "is temporarily unreachable. No synthetic "
                        "data generated."
                    )
                ) from exc

    # -----------------------------------------------------------------
    # Current AQI
    # -----------------------------------------------------------------

    async def get_current_aqi(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> CurrentAQIResponse:
        """Parse current model data, proxy indices, and WHO benchmarks."""

        raw_data = await self.get_raw_air_quality(
            lat,
            lon,
            client_override=client_override,
        )

        current = raw_data.get("current") or {}

        tz_name = raw_data.get("timezone", "UTC")

        utc_offset_sec = int(
            raw_data.get("utc_offset_seconds", 0)
        )

        tz_local = timezone(
            timedelta(seconds=utc_offset_sec)
        )

        grid_lat = float(
            raw_data.get("latitude", lat)
        )

        grid_lon = float(
            raw_data.get("longitude", lon)
        )

        # Actual upstream pollutant concentrations.
        pm2_5_val = _get_non_negative_float(
            current.get("pm2_5")
        )

        pm10_val = _get_non_negative_float(
            current.get("pm10")
        )

        no2_val = _get_non_negative_float(
            current.get("nitrogen_dioxide")
        )

        so2_val = _get_non_negative_float(
            current.get("sulphur_dioxide")
        )

        o3_val = _get_non_negative_float(
            current.get("ozone")
        )

        raw_co = _get_non_negative_float(
            current.get("carbon_monoxide")
        )

        uv_val = _get_non_negative_float(
            current.get("uv_index")
        )

        # Open-Meteo CO is in µg/m³.
        co_mg = (
            round(raw_co / 1000.0, 2)
            if raw_co is not None
            else None
        )

        # CPCB model proxy.
        cpcb_result = calculate_cpcb_model_proxy(
            pm2_5=pm2_5_val,
            pm10=pm10_val,
            no2=no2_val,
            so2=so2_val,
            co=co_mg,
            o3=o3_val,
        )

        # US EPA model proxy.
        epa_result = calculate_epa_model_proxy(
            pm2_5=pm2_5_val,
            pm10=pm10_val,
            no2=no2_val,
            so2=so2_val,
            co=co_mg,
            o3=o3_val,
        )

        # WHO 2021 benchmark comparison.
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

        # Actual model timestamps.
        dt_utc = _parse_to_utc(
            current.get("time")
        )

        dt_local = dt_utc.astimezone(tz_local)

        model_valid_utc_str = dt_utc.strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        model_valid_local_str = dt_local.isoformat()

        retrieved_at = _get_retrieval_timestamp(raw_data)

        provenance = ProvenanceMetadata(
            source_provider="Open-Meteo Air Quality API",
            native_atmospheric_model="ECMWF CAMS Global (IFS-AER)",
            native_spatial_resolution="0.4° (~45 km)",
            native_temporal_resolution="3-hourly",
            temporal_processing=_get_temporal_processing(raw_data),
            data_provenance="MODEL_ANALYSIS",
            is_ground_observation=False,
            model_cycle_utc=None,
            model_valid_utc=model_valid_utc_str,
            model_valid_local=model_valid_local_str,
            retrieved_at_utc=retrieved_at,
        )

        pollutants_coll = PollutantsCollection(
            pm2_5=PollutantDetail(
                concentration=pm2_5_val,
                unit="µg/m³",
            ),
            pm10=PollutantDetail(
                concentration=pm10_val,
                unit="µg/m³",
            ),
            no2=PollutantDetail(
                concentration=no2_val,
                unit="µg/m³",
            ),
            o3=PollutantDetail(
                concentration=o3_val,
                unit="µg/m³",
            ),
            so2=PollutantDetail(
                concentration=so2_val,
                unit="µg/m³",
            ),
            co=PollutantDetail(
                concentration=co_mg,
                unit="mg/m³",
            ),
            nh3=PollutantDetail(
                concentration=None,
                unit="µg/m³",
            ),
            pb=PollutantDetail(
                concentration=None,
                unit="µg/m³",
            ),
            uv_index=PollutantDetail(
                concentration=uv_val,
                unit="index",
            ),
        )

        return CurrentAQIResponse(
            location=LocationMetadata(
                latitude=lat,
                longitude=lon,
                grid_latitude=grid_lat,
                grid_longitude=grid_lon,
                timezone=tz_name,
            ),
            cpcb_model_proxy=CPCBModelProxyResponse(
                **cpcb_result
            ),
            us_epa_model_proxy=USEPAModelProxyResponse(
                **epa_result
            ),
            pollutants=pollutants_coll,
            who_guideline_benchmark=[
                WHOGuidelineBenchmarkItem(**item)
                for item in who_benchmarks
            ],
            provenance=provenance,
        )

    # -----------------------------------------------------------------
    # AQI Forecast
    # -----------------------------------------------------------------

    async def get_forecast(
        self,
        lat: float,
        lon: float,
        client_override: Optional[httpx.AsyncClient] = None,
    ) -> ForecastAQIResponse:
        """Parse 24-hour model predictions using actual hourly data."""

        raw_data = await self.get_raw_air_quality(
            lat,
            lon,
            client_override=client_override,
        )

        hourly = raw_data.get("hourly") or {}

        times = hourly.get("time") or []

        pm2_5_series = hourly.get("pm2_5") or []

        pm10_series = hourly.get("pm10") or []

        no2_series = hourly.get("nitrogen_dioxide") or []

        # First 24 available hourly timestamps.
        times = times[:24]

        tz_name = raw_data.get("timezone", "UTC")

        utc_offset_sec = int(
            raw_data.get("utc_offset_seconds", 0)
        )

        tz_local = timezone(
            timedelta(seconds=utc_offset_sec)
        )

        grid_lat = float(
            raw_data.get("latitude", lat)
        )

        grid_lon = float(
            raw_data.get("longitude", lon)
        )

        forecast_items: List[HourlyForecastItem] = []

        for i, t_str in enumerate(times):

            # Read actual hourly pollutant concentrations.
            p25 = _get_non_negative_float(
                pm2_5_series[i]
                if i < len(pm2_5_series)
                else None
            )

            p10 = _get_non_negative_float(
                pm10_series[i]
                if i < len(pm10_series)
                else None
            )

            no2 = _get_non_negative_float(
                no2_series[i]
                if i < len(no2_series)
                else None
            )

            # Convert timestamps to UTC and local time.
            try:

                dt_step_utc = _parse_to_utc(t_str)

                step_utc_str = dt_step_utc.strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )

                step_local_str = dt_step_utc.astimezone(
                    tz_local
                ).isoformat()

            except (
                ValueError,
                TypeError,
                AttributeError,
            ):

                logger.warning(
                    f"Invalid hourly forecast timestamp "
                    f"at index {i}: {t_str}"
                )

                step_utc_str = str(t_str)

                step_local_str = str(t_str)

            # CPCB proxy using actual available values.
            cpcb_proxy = calculate_cpcb_model_proxy(
                pm2_5=p25,
                pm10=p10,
                no2=no2,
            )

            cpcb_idx = cpcb_proxy.get("proxy_index")

            cat_name = cpcb_proxy.get("category")

            # EPA proxy using actual available values.
            epa_proxy = calculate_epa_model_proxy(
                pm2_5=p25,
                pm10=p10,
                no2=no2,
            )

            epa_idx = epa_proxy.get("proxy_index")

            forecast_items.append(
                HourlyForecastItem(
                    time_utc=step_utc_str,
                    time_local=step_local_str,
                    cpcb_proxy_index=cpcb_idx,
                    us_proxy_index=epa_idx,
                    pm2_5=p25,
                    pm10=p10,
                    category=cat_name,
                )
            )

        # First actual forecast timestamp.
        first_utc = (
            forecast_items[0].time_utc
            if forecast_items
            else datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        )

        first_local = (
            forecast_items[0].time_local
            if forecast_items
            else datetime.now(tz_local).isoformat()
        )

        retrieved_at = _get_retrieval_timestamp(raw_data)

        provenance = ProvenanceMetadata(
            source_provider="Open-Meteo Air Quality API",
            native_atmospheric_model="ECMWF CAMS Global (IFS-AER)",
            native_spatial_resolution="0.4° (~45 km)",
            native_temporal_resolution="3-hourly",
            temporal_processing=_get_temporal_processing(raw_data),
            data_provenance="MODEL_FORECAST",
            is_ground_observation=False,
            model_cycle_utc=None,
            model_valid_utc=first_utc,
            model_valid_local=first_local,
            retrieved_at_utc=retrieved_at,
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


# ---------------------------------------------------------------------
# Shared application service
# ---------------------------------------------------------------------

open_meteo_service = OpenMeteoService()
