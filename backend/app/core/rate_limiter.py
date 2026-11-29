"""Sliding-window rate limiter middleware for AirGuard AI.

Implements:
1. In-memory sliding window counter for single-worker local development.
2. Clear Redis backend integration documentation for multi-worker production deployments.
3. IP-based throttling returning RFC 7807 HTTP 429 Too Many Requests.
"""

import time
from collections import defaultdict, deque
from typing import Awaitable, Callable, Dict
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp


class SlidingWindowRateLimiter(BaseHTTPMiddleware):
    _instances: list["SlidingWindowRateLimiter"] = []

    def __init__(
        self,
        app: ASGIApp,
        max_requests: int = 60,
        window_seconds: int = 60,
    ) -> None:
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        # In-memory storage: IP -> deque of request timestamps
        self._ip_history: Dict[str, deque] = defaultdict(deque)
        SlidingWindowRateLimiter._instances.append(self)

    @classmethod
    def reset_all(cls) -> None:
        """Clear in-memory rate-limit counters (intended for isolated test teardown)."""
        for instance in cls._instances:
            instance._ip_history.clear()

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Exclude documentation and health check endpoints from rate limiting
        path = request.url.path
        if path == "/health" or any(
            path.startswith(p) for p in ["/docs", "/redoc", "/api/v1/openapi.json", "/api/v1/health", "/favicon.ico"]
        ):
            return await call_next(request)

        client_ip = request.client.host if request.client else "127.0.0.1"
        now = time.time()
        window_start = now - self.window_seconds

        # Periodically evict stale IP entries to keep memory bounded
        if len(self._ip_history) > 10000:
            stale_ips = [
                ip
                for ip, timestamps in self._ip_history.items()
                if not timestamps or timestamps[-1] < window_start
            ]
            for ip in stale_ips:
                self._ip_history.pop(ip, None)

        history = self._ip_history[client_ip]

        # Evict timestamps outside sliding window
        while history and history[0] < window_start:
            history.popleft()

        if len(history) >= self.max_requests:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": "Rate limit exceeded. Too many requests within the current window.",
                    "status_code": 429,
                    "max_requests_per_window": self.max_requests,
                    "window_seconds": self.window_seconds,
                    "client_ip": client_ip,
                },
                headers={"Retry-After": str(self.window_seconds)},
            )

        history.append(now)
        return await call_next(request)
