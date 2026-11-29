"""FastAPI Main Application Entrypoint for AirGuard AI."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.exceptions import AirGuardException, UpstreamServiceUnavailableException
from app.core.logging import logger
from app.core.rate_limiter import SlidingWindowRateLimiter
from app.db.session import init_db


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application startup and shutdown lifecycle."""
    if settings.ENVIRONMENT.lower() != "production":
        logger.info("Initializing AirGuard AI Database tables (local dev mode)...")
        init_db()
    else:
        logger.info("Production mode: automatic table creation disabled; schema is managed via Alembic migrations.")
    logger.info("AirGuard AI Platform successfully started.")
    yield
    logger.info("AirGuard AI shutting down.")


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Real-World Environmental Intelligence & Urban Air Quality Assistant",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=lifespan,
)

# Exception Handler for Upstream Failures (HTTP 503)
@app.exception_handler(UpstreamServiceUnavailableException)
async def upstream_service_unavailable_handler(
    request: Request, exc: UpstreamServiceUnavailableException
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "status_code": exc.status_code,
            "error_type": "UpstreamServiceUnavailable",
            "zero_fabrication_policy": "Enforced. No synthetic data generated.",
        },
    )

# Generic AirGuard custom exception handler
@app.exception_handler(AirGuardException)
async def airguard_exception_handler(request: Request, exc: AirGuardException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "status_code": exc.status_code,
            "error_type": exc.__class__.__name__,
        },
    )

# Exception handler for Pydantic input validation (HTTP 422)
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "detail": jsonable_encoder(exc.errors()),
            "status_code": 422,
            "error_type": "ValidationError",
        },
    )

class SecurityHeadersMiddleware:
    """Pure ASGI middleware appending defensive HTTP security headers without buffering responses."""

    BASE_HEADERS = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"permissions-policy", b"geolocation=(), microphone=(), camera=()"),
        (b"x-permitted-cross-domain-policies", b"none"),
    ]

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing_names = {name.lower() for name, _ in headers}
                for name, value in self.BASE_HEADERS:
                    if name not in existing_names:
                        headers.append((name, value))
                if path.startswith(f"{settings.API_V1_STR}/auth") and b"cache-control" not in existing_names:
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def get_cors_middleware_kwargs(origins: list[str], environment: str) -> dict:
    """Build non-breaking CORS middleware options with a wildcard allow_credentials guard."""
    cleaned_origins = list(origins or [])
    has_wildcard = "*" in cleaned_origins
    if has_wildcard and environment.lower() == "production":
        logger.warning(
            "Wildcard '*' origin is active in BACKEND_CORS_ORIGINS in production; "
            "disabling allow_credentials for CORS safety. Configure explicit frontend origins."
        )
    return {
        "allow_origins": cleaned_origins,
        "allow_credentials": not has_wildcard,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }


# Configure Cross-Origin Resource Sharing (CORS)
app.add_middleware(
    CORSMiddleware,
    **get_cors_middleware_kwargs(settings.BACKEND_CORS_ORIGINS, settings.ENVIRONMENT),
)

# Mount sliding-window rate limiter (60 requests/minute per client IP)
app.add_middleware(
    SlidingWindowRateLimiter,
    max_requests=settings.RATE_LIMIT_PER_MINUTE if hasattr(settings, "RATE_LIMIT_PER_MINUTE") else 60,
    window_seconds=60,
)

# Mount defensive HTTP security headers as outermost middleware
app.add_middleware(SecurityHeadersMiddleware)

# Mount API v1 router
app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/", tags=["System"])
async def root() -> Dict[str, str]:
    return {
        "project": settings.PROJECT_NAME,
        "status": "operational",
        "documentation": "/docs",
        "version": "1.0.0",
    }


@app.get("/health", tags=["System"])
async def root_health() -> Dict[str, str]:
    """Root liveness probe returning system status."""
    return {
        "status": "healthy",
        "project": settings.PROJECT_NAME,
        "version": "1.0.0",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    import os
    import uvicorn
    port = int(os.environ.get("PORT", getattr(settings, "PORT", 8000)))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)

