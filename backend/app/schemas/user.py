"""User and Profile schemas."""

from typing import Optional
from pydantic import BaseModel, Field, field_validator

VALID_SENSITIVITY_LEVELS = {
    "NORMAL",
    "ASTHMATIC",
    "CARDIOVASCULAR",
    "ELDERLY",
    "CHILD",
    "ATHLETE",
}


def _normalize_email(v: str) -> str:
    cleaned = v.strip().lower()
    if "@" not in cleaned or "." not in cleaned.split("@", 1)[1]:
        raise ValueError("Invalid email address format")
    return cleaned


def _normalize_sensitivity(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    normalized = v.strip().upper()
    if normalized not in VALID_SENSITIVITY_LEVELS:
        raise ValueError(
            f"Invalid sensitivity_level '{v}'. Allowed values: {sorted(VALID_SENSITIVITY_LEVELS)}"
        )
    return normalized


class UserRegister(BaseModel):
    email: str = Field(..., min_length=5, max_length=255, description="Citizen email address")
    password: str = Field(..., min_length=6, max_length=128)
    full_name: str = Field("", max_length=255)
    sensitivity_level: str = "NORMAL"  # NORMAL | ASTHMATIC | CARDIOVASCULAR | ELDERLY | CHILD | ATHLETE

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_email(v)

    @field_validator("sensitivity_level")
    @classmethod
    def validate_sensitivity(cls, v: str) -> str:
        return _normalize_sensitivity(v) or "NORMAL"


class UserLogin(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_email(v)


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class UserProfileResponse(BaseModel):
    id: str
    sensitivity_level: str
    home_lat: Optional[float] = None
    home_lon: Optional[float] = None
    work_lat: Optional[float] = None
    work_lon: Optional[float] = None
    notify_on_poor_aqi: bool = True
    alert_threshold_aqi: int = 100


class UserResponse(BaseModel):
    id: str
    email: str
    full_name: str
    role: str
    profile: Optional[UserProfileResponse] = None


class UserProfileUpdate(BaseModel):
    sensitivity_level: Optional[str] = None
    home_lat: Optional[float] = Field(None, ge=-90.0, le=90.0)
    home_lon: Optional[float] = Field(None, ge=-180.0, le=180.0)
    work_lat: Optional[float] = Field(None, ge=-90.0, le=90.0)
    work_lon: Optional[float] = Field(None, ge=-180.0, le=180.0)
    notify_on_poor_aqi: Optional[bool] = None
    alert_threshold_aqi: Optional[int] = Field(None, ge=0, le=500)

    @field_validator("sensitivity_level")
    @classmethod
    def validate_sensitivity(cls, v: Optional[str]) -> Optional[str]:
        return _normalize_sensitivity(v)
