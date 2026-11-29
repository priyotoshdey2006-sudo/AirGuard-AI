"""Schemas for the Contextual AI Air Quality Assistant."""

from typing import List, Optional
from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    session_id: Optional[str] = Field(None, max_length=64)
    latitude: Optional[float] = Field(None, ge=-90.0, le=90.0)
    longitude: Optional[float] = Field(None, ge=-180.0, le=180.0)
    sensitivity_level: Optional[str] = Field("NORMAL", max_length=32)
    current_aqi: Optional[int] = Field(None, ge=0, le=500)
    category: Optional[str] = Field(None, max_length=64)
    dominant_pollutant: Optional[str] = Field(None, max_length=32)
    location_name: Optional[str] = Field(None, max_length=120)


class ContextData(BaseModel):
    location: str = "Detected Area"
    current_aqi: Optional[int] = None
    category: str = "Unavailable"
    dominant_pollutant: str = "unknown"
    sensitivity_profile: str = "NORMAL"
    is_live_data_available: bool = True


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    model_provider: str = "Gemini-2.0-Flash"
    context_used: ContextData
    suggested_followups: List[str] = []
