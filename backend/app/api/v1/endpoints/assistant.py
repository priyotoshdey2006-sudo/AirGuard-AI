"""Conversational AI Assistant endpoint grounded in local atmospheric facts."""

from fastapi import APIRouter
from app.schemas.aqi import extract_primary_aqi_proxy
from app.schemas.assistant import ChatRequest, ChatResponse, ContextData
from app.services.ai_engine import ai_engine
from app.services.open_meteo import open_meteo_service

router = APIRouter()


@router.post("/chat", response_model=ChatResponse, tags=["AI Assistant"])
async def chat_with_copilot(payload: ChatRequest) -> ChatResponse:
    """Interact with AirGuard Copilot. Injects grounded atmospheric metrics to eliminate hallucinations."""
    lat = payload.latitude if payload.latitude is not None else 28.6139
    lon = payload.longitude if payload.longitude is not None else 77.2090

    # 1. If client already supplied active, verified dashboard metrics, use them directly
    if payload.current_aqi is not None:
        context = ContextData(
            location=payload.location_name or f"Area ({round(lat, 2)}, {round(lon, 2)})",
            current_aqi=payload.current_aqi,
            category=payload.category or "Moderate",
            dominant_pollutant=payload.dominant_pollutant or "pm2_5",
            sensitivity_profile=payload.sensitivity_level or "NORMAL",
            is_live_data_available=True,
        )
    else:
        # 2. Fetch live grounded atmospheric metrics from Open-Meteo model service
        try:
            aqi_data = await open_meteo_service.get_current_aqi(lat, lon)
            aqi_val, category_val, dominant_val = extract_primary_aqi_proxy(aqi_data)
            loc_name = payload.location_name or aqi_data.location.timezone or f"Area ({round(lat, 2)}, {round(lon, 2)})"

            context = ContextData(
                location=loc_name,
                current_aqi=aqi_val,
                category=category_val or "Moderate",
                dominant_pollutant=dominant_val or "pm2_5",
                sensitivity_profile=payload.sensitivity_level or "NORMAL",
                is_live_data_available=aqi_val is not None,
            )
        except Exception:
            # If live model telemetry is unreachable, communicate unavailability honestly. Never fabricate numbers.
            context = ContextData(
                location=payload.location_name or f"Area ({round(lat, 2)}, {round(lon, 2)})",
                current_aqi=None,
                category="Unavailable",
                dominant_pollutant="unknown",
                sensitivity_profile=payload.sensitivity_level or "NORMAL",
                is_live_data_available=False,
            )

    return await ai_engine.get_assistant_chat(payload.message, context)
