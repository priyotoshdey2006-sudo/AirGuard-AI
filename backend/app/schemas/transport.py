"""Schemas for sustainable transport, commute planning, and carbon metrics."""

from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field


class RouteCompareRequest(BaseModel):
    origin_lat: float = Field(..., ge=-90.0, le=90.0)
    origin_lon: float = Field(..., ge=-180.0, le=180.0)
    dest_lat: float = Field(..., ge=-90.0, le=90.0)
    dest_lon: float = Field(..., ge=-180.0, le=180.0)
    distance_km: Optional[float] = Field(None, ge=0.1, le=1000.0)
    origin_name: str = "Origin"
    dest_name: str = "Destination"


class RouteOption(BaseModel):
    mode: str  # WALK | BICYCLE | ELECTRIC_BUS | METRO | EV | ICE_CAR
    mode_label: str
    duration_minutes: float
    co2_kg: float
    co2_saved_kg: float
    aqi_exposure_score: float  # Inhaled pollutant intake index based on ventilation rate + ambient AQI
    exposure_level: str  # LOW | MODERATE | HIGH
    recommended: bool = False
    recommendation_reason: str = ""


class RouteCompareResponse(BaseModel):
    distance_km: float
    origin_name: str
    dest_name: str
    options: List[RouteOption]
    cleanest_mode: str
    lowest_carbon_mode: str
    total_trees_equivalent: float


class TravelLogCreate(BaseModel):
    mode: str = Field(..., min_length=2, max_length=50)
    origin_name: str = Field("Origin", max_length=200)
    destination_name: str = Field("Destination", max_length=200)
    distance_km: float = Field(..., gt=0.0, le=2000.0)
    duration_minutes: float = Field(0.0, ge=0.0, le=10000.0)
    avg_aqi_exposure: float = Field(50.0, ge=0.0, le=500.0)
    co2_emitted_kg: float = Field(0.0, ge=0.0)
    co2_saved_kg: float = Field(0.0, ge=0.0)


class TravelLogResponse(BaseModel):
    id: str
    mode: str
    origin_name: str
    destination_name: str
    distance_km: float
    duration_minutes: float
    avg_aqi_exposure: float
    co2_emitted_kg: float
    co2_saved_kg: float
    created_at: datetime
