"""Bounded HTTP rate limits and operational health endpoints."""

import asyncio
from collections import Counter, defaultdict
from time import monotonic

from fastapi import APIRouter, Request
from redis.exceptions import RedisError
from sqlalchemy import text
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.database import async_session_maker

operations_router = APIRouter(include_in_schema=False)
_requests: Counter[int] = Counter()
_duration: defaultdict[int, float] = defaultdict(float)
_AUTH_PATHS = {"/oauth/token", "/api/v2/oauth/token", "/users", "/api/v2/users", "/api/v2/email/resend", "/verify-email"}
_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return {count, redis.call('TTL', KEYS[1])}
"""


class PublicHTTPMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = monotonic()
        status = 500

        async def measured_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            response = await self._rate_limit(scope)
            if response is not None:
                await response(scope, receive, measured_send)
            else:
                await self.app(scope, receive, measured_send)
        finally:
            _requests[status] += 1
            _duration[status] += monotonic() - started

    async def _rate_limit(self, scope: Scope) -> JSONResponse | None:
        settings = get_settings()
        path = scope["path"].rstrip("/")
        if path in ("/health", "/ready", "/metrics", "") or path.startswith("/internal/"):
            return None
        auth = scope["method"] == "POST" and path in _AUTH_PATHS
        limit = settings.auth_rate_limit_requests if auth else settings.rate_limit_requests
        window = settings.auth_rate_limit_window_seconds if auth else settings.rate_limit_window_seconds
        if limit <= 0:
            return None
        redis = getattr(scope["app"].state, "rate_limit_redis", None)
        address = scope["client"][0] if scope.get("client") else "unknown"
        key = f"http-rate:v1:{'auth' if auth else 'general'}:{address}"
        try:
            if redis is None:
                raise RedisError("Rate limiter is not connected")
            count, ttl = await asyncio.wait_for(redis.eval(_LIMIT_SCRIPT, 1, key, max(window, 1)), timeout=1)
        except (RedisError, TimeoutError):
            if settings.server_mode == "production" and auth:
                return JSONResponse({"error": "Authentication temporarily unavailable"}, status_code=503,
                                    headers={"Retry-After": "5"})
            return None
        if count > limit:
            return JSONResponse({"error": "Too many requests"}, status_code=429,
                                headers={"Retry-After": str(max(ttl, 1))})
        return None


@operations_router.get("/ready")
async def readiness(request: Request) -> JSONResponse:
    async def database() -> bool:
        async with async_session_maker() as session:
            await session.execute(text("SELECT 1"))
        return True

    async def cache() -> bool:
        redis = getattr(request.app.state, "rate_limit_redis", None)
        return bool(redis and await redis.ping())

    checks = {}
    for name, result in zip(("database", "redis"), await asyncio.gather(
        asyncio.wait_for(database(), timeout=2), asyncio.wait_for(cache(), timeout=2), return_exceptions=True,
    ), strict=True):
        checks[name] = result is True
    ready = all(checks.values())
    return JSONResponse({"ready": ready, "checks": checks}, status_code=200 if ready else 503)


@operations_router.get("/metrics", response_class=PlainTextResponse)
async def metrics() -> PlainTextResponse:
    lines = [
        "# TYPE akatsuki_http_requests_total counter",
        *(f'akatsuki_http_requests_total{{status="{code}"}} {count}' for code, count in sorted(_requests.items())),
        "# TYPE akatsuki_http_request_duration_seconds_total counter",
        *(f'akatsuki_http_request_duration_seconds_total{{status="{code}"}} {total:.6f}'
          for code, total in sorted(_duration.items())),
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
