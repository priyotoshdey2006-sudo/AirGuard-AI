"""Schemas for community crowdsourced pollution reporting."""

from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator


class CommunityReportCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=150)
    description: str = Field("", max_length=1000)
    category: str = Field(
        ...,
        min_length=2,
        max_length=50,
        description="STUBBLE_BURNING | INDUSTRIAL_EMISSION | VEHICULAR_SMOKE | CONSTRUCTION_DUST | GARBAGE_BURNING | OTHER",
    )
    severity: int = Field(3, ge=1, le=5)
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    image_url: Optional[str] = Field(None, max_length=500)
    reporter_name: str = Field("Anonymous Citizen", max_length=100)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
            raise ValueError("image_url must use http:// or https:// scheme")
        return cleaned


class CommunityReportResponse(BaseModel):
    id: str
    title: str
    description: str
    category: str
    severity: int
    latitude: float
    longitude: float
    image_url: Optional[str] = None
    status: str
    upvotes_count: int
    reporter_name: str
    created_at: datetime
    distance_km: Optional[float] = None


class CommunityReportList(BaseModel):
    total: int
    reports: List[CommunityReportResponse]
