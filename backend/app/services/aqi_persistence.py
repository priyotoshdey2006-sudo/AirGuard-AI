"""Atmospheric AQI persistence, persistent cache, and geospatial PostGIS querying service.

Handles:
1. Persistent PostgreSQL caching via the `aqi_cache` table across restarts.
2. Persistence of atmospheric model analyses into PostgreSQL + PostGIS (`aqi_records`).
3. Prevention of duplicate grid records via composite constraints and uniqueness checks.
4. PostGIS ST_DWithin / ST_Distance spatial queries leveraging GiST indexes.
5. Python Haversine fallback for standalone lightweight SQLite unit testing.
6. Strict adherence to zero-fabrication, non-truncation, and scientific provenance contracts.
"""

from datetime import datetime, timedelta, timezone
import json
import math
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from geoalchemy2 import Geography
from geoalchemy2.elements import WKTElement

from app.core.config import settings
from app.core.logging import logger
from app.models.aqi_cache import AQICache
from app.models.aqi_record import AQIRecord
from app.schemas.aqi import (
    CPCBModelProxyResponse,
    CurrentAQIResponse,
    HourlyForecastItem,
    PollutantDetail,
    PollutantsCollection,
    ProvenanceMetadata,
    USEPAModelProxyResponse,
)
from app.schemas.spatial import NearbyAQIGridItem


STALE_NOTICE_MARKER = " IMPORTANT: Previously retrieved upstream model data"


def parse_to_utc(raw_time: Optional[str]) -> datetime:
    """Parse an ISO 8601 timestamp into timezone-aware UTC."""
    if not raw_time:
        return datetime.now(timezone.utc)

    clean_str = raw_time.replace("Z", "+00:00") if raw_time.endswith("Z") else raw_time
    parsed = datetime.fromisoformat(clean_str)

    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)

    return parsed.replace(tzinfo=timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime object is timezone-aware UTC (handles SQLite naive reads)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_temporal_processing(text: Optional[str], max_len: int = 255) -> str:
    """Strip transient stale-cache banners and clamp to column length limits."""
    base = (text or "Hourly output as provided by upstream atmospheric API").split(
        STALE_NOTICE_MARKER, 1
    )[0].strip()
    if len(base) <= max_len:
        return base
    return base[: max_len - 3].rstrip() + "..."


def haversine_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the great-circle distance between two geographic coordinates in kilometers."""
    r = 6371.0  # Mean radius of Earth in km
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(r * c, 3)


def _reconstruct_raw_payload_from_cache_row(row: AQICache) -> Dict[str, Any]:
    """Reconstruct a normalized upstream payload dict from typed AQICache columns."""
    valid_utc = ensure_utc(row.model_valid_utc)
    co_ug_m3 = round(row.co * 1000.0, 4) if row.co is not None else None

    hourly_times: List[str] = []
    hourly_pm25: List[Optional[float]] = []
    hourly_pm10: List[Optional[float]] = []
    hourly_no2: List[Optional[float]] = []
    try:
        parsed_hourly = json.loads(row.forecast_hourly_json or "[]")
        if isinstance(parsed_hourly, list):
            for item in parsed_hourly:
                if isinstance(item, dict) and item.get("time_utc"):
                    hourly_times.append(str(item["time_utc"]))
                    hourly_pm25.append(item.get("pm2_5"))
                    hourly_pm10.append(item.get("pm10"))
                    hourly_no2.append(item.get("no2"))
    except Exception:
        pass

    return {
        "latitude": row.grid_latitude,
        "longitude": row.grid_longitude,
        "timezone": row.timezone or "UTC",
        "utc_offset_seconds": row.utc_offset_seconds if row.utc_offset_seconds is not None else 0,
        "current": {
            "time": valid_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pm2_5": row.pm2_5,
            "pm10": row.pm10,
            "nitrogen_dioxide": row.no2,
            "sulphur_dioxide": row.so2,
            "ozone": row.o3,
            "carbon_monoxide": co_ug_m3,
            "ammonia": row.nh3,
            "uv_index": row.uv_index,
        },
        "hourly": {
            "time": hourly_times,
            "pm2_5": hourly_pm25,
            "pm10": hourly_pm10,
            "nitrogen_dioxide": hourly_no2,
        },
        "_airguard_provider_meta": {
            "source_provider": row.source_provider,
            "native_atmospheric_model": row.native_atmospheric_model,
            "native_spatial_resolution": row.native_spatial_resolution,
            "native_temporal_resolution": row.native_temporal_resolution,
            "temporal_processing": row.temporal_processing,
            "is_ground_observation": row.is_ground_observation,
        },
    }


class AQIPersistenceService:
    @staticmethod
    async def get_cached_air_quality(
        session: AsyncSession,
        location_key: str,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve a persisted cache entry from the `aqi_cache` table."""
        stmt = (
            select(AQICache)
            .where(AQICache.location_key == location_key)
            .order_by(AQICache.retrieved_at_utc.desc())
            .limit(1)
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None

        retrieved_dt = ensure_utc(row.retrieved_at_utc)
        expires_dt = ensure_utc(row.expires_at_utc)

        raw_data: Optional[Dict[str, Any]] = None
        if row.raw_payload_json:
            try:
                parsed = json.loads(row.raw_payload_json)
                if isinstance(parsed, dict):
                    raw_data = parsed
            except Exception as exc:
                logger.warning(f"Failed to decode raw_payload_json for {location_key}: {exc}")

        if raw_data is None:
            raw_data = _reconstruct_raw_payload_from_cache_row(row)

        return {
            "data": raw_data,
            "retrieved_at_utc": retrieved_dt,
            "expires_at_utc": expires_dt,
            "fetched_at": retrieved_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    @staticmethod
    async def upsert_cached_air_quality(
        session: AsyncSession,
        location_key: str,
        raw_data: Dict[str, Any],
        current_dto: CurrentAQIResponse,
        forecast_items: List[HourlyForecastItem],
        retrieved_at_utc: datetime,
        expires_at_utc: datetime,
    ) -> AQICache:
        """Insert or update the persistent `aqi_cache` row for a geographic cell."""
        retrieved_dt = ensure_utc(retrieved_at_utc)
        expires_dt = ensure_utc(expires_at_utc)

        clean_payload = {
            k: v
            for k, v in raw_data.items()
            if k not in ("_airguard_cache_status", "_airguard_retrieved_at_utc")
        }
        raw_payload_json = json.dumps(clean_payload)
        forecast_hourly_json = json.dumps([item.model_dump() for item in forecast_items])

        grid_lat = (
            current_dto.location.grid_latitude
            if current_dto.location.grid_latitude is not None
            else current_dto.location.latitude
        )
        grid_lon = (
            current_dto.location.grid_longitude
            if current_dto.location.grid_longitude is not None
            else current_dto.location.longitude
        )
        p = current_dto.pollutants
        cpcb = current_dto.cpcb_model_proxy
        epa = current_dto.us_epa_model_proxy
        prov = current_dto.provenance

        utc_offset = raw_data.get("utc_offset_seconds")
        try:
            utc_offset_int = int(utc_offset) if utc_offset is not None else 0
        except (TypeError, ValueError):
            utc_offset_int = 0

        fields: Dict[str, Any] = {
            "location_key": location_key[:64],
            "grid_latitude": float(grid_lat),
            "grid_longitude": float(grid_lon),
            "cpcb_proxy_index": cpcb.proxy_index,
            "cpcb_category": cpcb.category[:32] if cpcb.category else None,
            "cpcb_dominant_pollutant": (
                cpcb.dominant_pollutant[:16] if cpcb.dominant_pollutant else None
            ),
            "cpcb_criteria_met": bool(cpcb.criteria_met),
            "cpcb_pollutant_count": int(cpcb.pollutant_count_evaluated),
            "us_proxy_index": epa.proxy_index,
            "us_category": epa.category[:32] if epa.category else None,
            "us_dominant_pollutant": (
                epa.dominant_pollutant[:16] if epa.dominant_pollutant else None
            ),
            "pm2_5": p.pm2_5.concentration,
            "pm10": p.pm10.concentration,
            "no2": p.no2.concentration,
            "so2": p.so2.concentration,
            "co": p.co.concentration,
            "o3": p.o3.concentration,
            "nh3": p.nh3.concentration if p.nh3 else None,
            "pb": p.pb.concentration if p.pb else None,
            "uv_index": p.uv_index.concentration if p.uv_index else None,
            "source_provider": prov.source_provider[:64],
            "native_atmospheric_model": prov.native_atmospheric_model[:64],
            "native_spatial_resolution": prov.native_spatial_resolution[:32],
            "native_temporal_resolution": prov.native_temporal_resolution[:32],
            "temporal_processing": sanitize_temporal_processing(prov.temporal_processing, 255),
            "data_provenance": prov.data_provenance[:32],
            "is_ground_observation": bool(prov.is_ground_observation),
            "model_cycle_utc": None,
            "model_valid_utc": parse_to_utc(prov.model_valid_utc),
            "model_valid_local": prov.model_valid_local[:64],
            "timezone": (current_dto.location.timezone or "UTC")[:64],
            "utc_offset_seconds": utc_offset_int,
            "forecast_hourly_json": forecast_hourly_json,
            "raw_payload_json": raw_payload_json,
            "retrieved_at_utc": retrieved_dt,
            "expires_at_utc": expires_dt,
        }

        stmt = (
            select(AQICache)
            .where(AQICache.location_key == location_key)
            .order_by(AQICache.retrieved_at_utc.desc())
            .limit(1)
        )
        existing = (await session.execute(stmt)).scalar_one_or_none()
        if existing is not None:
            for attr, val in fields.items():
                setattr(existing, attr, val)
            await session.commit()
            await session.refresh(existing)
            return existing

        record = AQICache(**fields)
        session.add(record)
        try:
            await session.commit()
            await session.refresh(record)
            return record
        except IntegrityError:
            await session.rollback()
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is None:
                raise
            for attr, val in fields.items():
                setattr(existing, attr, val)
            await session.commit()
            await session.refresh(existing)
            return existing

    @staticmethod
    async def persist_current_aqi(
        session: AsyncSession,
        current_data: CurrentAQIResponse,
    ) -> AQIRecord:
        """Persist verified atmospheric model data into database, preventing duplicates."""
        # Ensure we persist the actual upstream atmospheric model grid centroid, NOT the user query point
        grid_lat = (
            current_data.location.grid_latitude
            if current_data.location.grid_latitude is not None
            else current_data.location.latitude
        )
        grid_lon = (
            current_data.location.grid_longitude
            if current_data.location.grid_longitude is not None
            else current_data.location.longitude
        )
        location_key = f"{round(grid_lat, 2)}_{round(grid_lon, 2)}"
        model_valid_utc_dt = parse_to_utc(current_data.provenance.model_valid_utc)
        retrieved_dt = parse_to_utc(current_data.provenance.retrieved_at_utc)
        is_stale = bool(getattr(current_data.provenance, "is_stale", False))

        # Check for existing record at this grid point and valid timestamp
        query = select(AQIRecord).where(
            AQIRecord.grid_latitude == grid_lat,
            AQIRecord.grid_longitude == grid_lon,
            AQIRecord.model_valid_utc == model_valid_utc_dt,
        )
        existing = (await session.execute(query)).scalar_one_or_none()
        if existing:
            # Never overwrite retrieval or expiry timestamps when serving stale cached data
            if is_stale:
                return existing
            existing.retrieved_at_utc = retrieved_dt
            existing.expires_at_utc = retrieved_dt + timedelta(seconds=settings.AQI_CACHE_TTL_SECONDS)
            await session.commit()
            await session.refresh(existing)
            return existing

        # Extract pollutants safely
        p = current_data.pollutants
        cpcb = current_data.cpcb_model_proxy
        epa = current_data.us_epa_model_proxy
        prov = current_data.provenance

        # Create geometry: WKTElement for PostGIS, string representation for SQLite
        is_postgres = session.bind.dialect.name == "postgresql" if session.bind else False
        geom_val = (
            WKTElement(f"POINT({grid_lon} {grid_lat})", srid=4326)
            if is_postgres
            else f"POINT({grid_lon} {grid_lat})"
        )

        record = AQIRecord(
            location_key=location_key,
            grid_latitude=grid_lat,
            grid_longitude=grid_lon,
            geom=geom_val,
            # Nullable pollutants (never fabricated)
            pm2_5=p.pm2_5.concentration,
            pm10=p.pm10.concentration,
            no2=p.no2.concentration,
            so2=p.so2.concentration,
            co=p.co.concentration,
            o3=p.o3.concentration,
            nh3=p.nh3.concentration if p.nh3 else None,
            pb=p.pb.concentration if p.pb else None,
            uv_index=p.uv_index.concentration if p.uv_index else None,
            # CPCB Model Proxy
            cpcb_proxy_index=cpcb.proxy_index,
            cpcb_category=cpcb.category[:32] if cpcb.category else None,
            cpcb_dominant_pollutant=(
                cpcb.dominant_pollutant[:16] if cpcb.dominant_pollutant else None
            ),
            cpcb_criteria_met=cpcb.criteria_met,
            cpcb_pollutant_count=cpcb.pollutant_count_evaluated,
            # US EPA Model Proxy
            us_proxy_index=epa.proxy_index,
            us_category=epa.category[:32] if epa.category else None,
            us_dominant_pollutant=(
                epa.dominant_pollutant[:16] if epa.dominant_pollutant else None
            ),
            # Provenance & Resolution Metadata (clamped safely to column bounds)
            source_provider=prov.source_provider[:64],
            native_atmospheric_model=prov.native_atmospheric_model[:64],
            native_spatial_resolution=prov.native_spatial_resolution[:32],
            native_temporal_resolution=prov.native_temporal_resolution[:32],
            temporal_processing=sanitize_temporal_processing(prov.temporal_processing, 255),
            data_provenance=prov.data_provenance[:32],
            is_ground_observation=prov.is_ground_observation,
            # Timestamps
            model_cycle_utc=None,  # Nullable: never fabricated
            model_valid_utc=model_valid_utc_dt,
            model_valid_local=prov.model_valid_local[:64],
            retrieved_at_utc=retrieved_dt,
            expires_at_utc=retrieved_dt + timedelta(seconds=settings.AQI_CACHE_TTL_SECONDS),
        )

        session.add(record)
        await session.commit()
        await session.refresh(record)
        return record

    @staticmethod
    async def query_nearby_grids(
        session: AsyncSession,
        latitude: float,
        longitude: float,
        radius_km: float,
        limit: int = 10,
        target_time_utc: Optional[datetime] = None,
        include_forecast: bool = False,
    ) -> List[Tuple[AQIRecord, float]]:
        """Query atmospheric model grids within radius_km.

        Scientific Selection Policy:
        1. Current Conditions: Evaluates records valid at or prior to target_time_utc (model_valid_utc <= target_time).
           Furthest-future forecast records (model_valid_utc > target_time) are strictly excluded from current AQI.
        2. Forecast Policy: When include_forecast is True, future model forecasts are also evaluated.
        3. Deduplication: Per unique (grid_latitude, grid_longitude), the latest valid record is returned.
        4. Spatial Indexing: Uses PostGIS ST_DWithin / ST_Distance with functional GiST index on PostgreSQL.
        5. SQLite Fallback: Uses bounding-box prefiltering with Haversine distance.
        """
        eval_dt = target_time_utc or datetime.now(timezone.utc)
        if eval_dt.tzinfo is None:
            eval_dt = eval_dt.replace(tzinfo=timezone.utc)

        dialect_name = session.bind.dialect.name if session.bind else "sqlite"

        if dialect_name == "postgresql":
            pt_geog = func.ST_SetSRID(func.ST_MakePoint(longitude, latitude), 4326).cast(Geography)
            dist_km_expr = (func.ST_Distance(cast(AQIRecord.geom, Geography), pt_geog) / 1000.0).label("distance_km")

            rn_expr = (
                func.row_number()
                .over(
                    partition_by=[AQIRecord.grid_latitude, AQIRecord.grid_longitude],
                    order_by=AQIRecord.model_valid_utc.desc(),
                )
                .label("rn")
            )

            where_clauses = [
                func.ST_DWithin(cast(AQIRecord.geom, Geography), pt_geog, radius_km * 1000.0)
            ]
            if not include_forecast:
                where_clauses.append(AQIRecord.model_valid_utc <= eval_dt)

            subq = (
                select(
                    AQIRecord.id.label("rec_id"),
                    dist_km_expr,
                    rn_expr,
                )
                .where(*where_clauses)
                .subquery()
            )

            stmt = (
                select(AQIRecord, subq.c.distance_km)
                .join(subq, AQIRecord.id == subq.c.rec_id)
                .where(subq.c.rn == 1)
                .order_by(subq.c.distance_km.asc())
                .limit(limit)
            )
            res = await session.execute(stmt)
            rows = res.all()
            return [(row[0], float(round(row[1], 3))) for row in rows]

        # SQLite / In-Memory Fallback: Filter by approximate bounding box then compute Haversine
        delta_lat = radius_km / 111.0
        cos_lat = max(0.01, math.cos(math.radians(latitude)))
        delta_lon = radius_km / (111.0 * cos_lat)

        where_clauses = [
            AQIRecord.grid_latitude.between(latitude - delta_lat, latitude + delta_lat),
            AQIRecord.grid_longitude.between(longitude - delta_lon, longitude + delta_lon),
        ]
        if not include_forecast:
            where_clauses.append(AQIRecord.model_valid_utc <= eval_dt)

        stmt = select(AQIRecord).where(*where_clauses)
        res = await session.execute(stmt)
        candidates = res.scalars().all()

        # Deduplicate to keep only the latest record up to eval_dt per unique grid cell
        latest_by_grid: dict[tuple[float, float], AQIRecord] = {}
        for cand in candidates:
            grid_pt = (round(cand.grid_latitude, 4), round(cand.grid_longitude, 4))
            cand_valid = (
                cand.model_valid_utc.replace(tzinfo=timezone.utc)
                if cand.model_valid_utc.tzinfo is None
                else cand.model_valid_utc
            )
            if grid_pt not in latest_by_grid:
                latest_by_grid[grid_pt] = cand
            else:
                curr_valid = latest_by_grid[grid_pt].model_valid_utc
                if curr_valid.tzinfo is None:
                    curr_valid = curr_valid.replace(tzinfo=timezone.utc)
                if cand_valid > curr_valid:
                    latest_by_grid[grid_pt] = cand

        results: List[Tuple[AQIRecord, float]] = []
        for cand in latest_by_grid.values():
            dist = haversine_distance_km(latitude, longitude, cand.grid_latitude, cand.grid_longitude)
            if dist <= radius_km:
                results.append((cand, dist))

        results.sort(key=lambda item: (item[1], -item[0].model_valid_utc.timestamp()))
        return results[:limit]

    @staticmethod
    def record_to_grid_item(
        record: AQIRecord,
        distance_km: float,
        evaluation_time: Optional[datetime] = None,
    ) -> NearbyAQIGridItem:
        """Convert a database AQIRecord to a validated NearbyAQIGridItem schema."""
        eval_dt = evaluation_time or datetime.now(timezone.utc)
        if eval_dt.tzinfo is None:
            eval_dt = eval_dt.replace(tzinfo=timezone.utc)

        rec_valid = record.model_valid_utc
        if rec_valid.tzinfo is None:
            rec_valid = rec_valid.replace(tzinfo=timezone.utc)

        is_stale = (eval_dt - rec_valid).total_seconds() > settings.AQI_CACHE_TTL_SECONDS
        pollutants_coll = PollutantsCollection(
            pm2_5=PollutantDetail(concentration=record.pm2_5, unit="µg/m³"),
            pm10=PollutantDetail(concentration=record.pm10, unit="µg/m³"),
            no2=PollutantDetail(concentration=record.no2, unit="µg/m³"),
            o3=PollutantDetail(concentration=record.o3, unit="µg/m³"),
            so2=PollutantDetail(concentration=record.so2, unit="µg/m³"),
            co=PollutantDetail(concentration=record.co, unit="mg/m³"),
            nh3=PollutantDetail(concentration=record.nh3, unit="µg/m³") if record.nh3 is not None else None,
            pb=PollutantDetail(concentration=record.pb, unit="µg/m³") if record.pb is not None else None,
            uv_index=PollutantDetail(concentration=record.uv_index, unit="index") if record.uv_index is not None else None,
        )

        cpcb_proxy = None
        if record.cpcb_criteria_met and record.cpcb_proxy_index is not None:
            cpcb_proxy = CPCBModelProxyResponse(
                proxy_index=record.cpcb_proxy_index,
                category=record.cpcb_category or "Unknown",
                dominant_pollutant=record.cpcb_dominant_pollutant,
                index_type="CPCB_BREAKPOINT_BASED_MODEL_PROXY",
                criteria_met=record.cpcb_criteria_met,
                pollutant_count_evaluated=record.cpcb_pollutant_count,
                sub_indices={},
                regulatory_disclaimer="This value is a point-in-time model proxy applied to atmospheric reanalysis data.",
                criteria_explanation="CPCB minimum criteria met.",
            )

        epa_proxy = None
        if record.us_proxy_index is not None:
            epa_proxy = USEPAModelProxyResponse(
                proxy_index=record.us_proxy_index,
                category=record.us_category,
                dominant_pollutant=record.us_dominant_pollutant,
                index_type="US_EPA_BREAKPOINT_BASED_MODEL_PROXY",
                sub_indices={},
                regulatory_disclaimer="This value is a point-in-time model proxy applied to atmospheric reanalysis data.",
            )

        provenance = ProvenanceMetadata(
            source_provider=record.source_provider,
            native_atmospheric_model=record.native_atmospheric_model,
            native_spatial_resolution=record.native_spatial_resolution,
            native_temporal_resolution=record.native_temporal_resolution,
            temporal_processing=record.temporal_processing,
            data_provenance=record.data_provenance,
            is_ground_observation=record.is_ground_observation,
            model_cycle_utc=None,
            model_valid_utc=record.model_valid_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            model_valid_local=record.model_valid_local,
            retrieved_at_utc=record.retrieved_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            is_stale=is_stale,
            cache_status="stale_cache" if is_stale else "fresh_cache",
        )

        return NearbyAQIGridItem(
            grid_latitude=record.grid_latitude,
            grid_longitude=record.grid_longitude,
            distance_km=distance_km,
            model_valid_utc=record.model_valid_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            model_valid_local=record.model_valid_local,
            cpcb_model_proxy=cpcb_proxy,
            us_epa_model_proxy=epa_proxy,
            pollutants=pollutants_coll,
            provenance=provenance,
            spatial_resolution=record.native_spatial_resolution,
            is_stale=is_stale,
        )


aqi_persistence_service = AQIPersistenceService()
