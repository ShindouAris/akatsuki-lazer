"""Main application entry point."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.hubs.metadata import admin_router as metadata_admin_router
from app.api.hubs.metadata import get_online_count
from app.api.hubs.metadata import router as metadata_router
from app.api.hubs.multiplayer import router as multiplayer_router
from app.api.hubs.spectator import resume_score_processed_dispatcher, send_user_score_processed
from app.api.hubs.spectator import router as spectator_router
from app.api.internal.matchmaking import router as internal_matchmaking_router
from app.api.internal.metadata import router as internal_metadata_router
from app.api.internal.multiplayer import router as internal_multiplayer_router
from app.api.internal.spectator import notify_score_processed
from app.api.internal.spectator import router as internal_spectator_router
from app.api.v2 import router as api_v2_router
from app.api.v2.comments import pages as discussion_pages
from app.api.v2.moderation import pages as moderation_pages
from app.api.v2.news import pages as news_pages
from app.api.v2.oauth import router as oauth_router
from app.api.v2.profile_assets import assets_router
from app.api.v2.users import root_registration_router
from app.api.v2.verification import pages as verification_pages
from app.api.v2.wiki import pages as wiki_pages
from app.core.config import get_settings
from app.core.database import async_session_maker, close_db
from app.core.error import OsuError
from app.core.operability import PublicHTTPMiddleware, operations_router

# from app.core.database import init_db
from app.services.active_board import ActiveBoard, set_active_board
from app.services.hub_state import close_hub_state_service, get_hub_state_service
from app.services.leaderboard import Leaderboard, set_leaderboard
from app.services.rank_history import RankHistorySnapshotter
from app.services.score_worker import get_score_worker

from .logger import LOGGING_CONFIG, setup_logger

settings = get_settings()
debug = settings.debug and settings.server_mode != "production"
website = urlsplit(settings.website_url)
website_origin = f"{website.scheme}://{website.netloc}"
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    # Startup
    logger.info("Starting py-lazer-server...")
    # await init_db()
    # logger.info("Database initialized")

    # Initialize Redis hub state service
    hub_state = await get_hub_state_service()
    app.state.hub_state = hub_state
    logger.info("Redis hub state service initialized")
    if not settings.use_external_spectator:
        resume_score_processed_dispatcher()
        logger.info("Spectator score-processed dispatcher resumed")

    # Score statistics worker: updates user stats after submission, then tells the client via the spectator hub.
    score_worker = get_score_worker()
    score_worker.on_processed = (
        notify_score_processed if settings.use_external_spectator else send_user_score_processed
    )
    app.state.rate_limit_redis = hub_state.redis
    if settings.email_verification_required and not (settings.smtp_host and settings.smtp_from):
        raise RuntimeError("Email verification requires SMTP_HOST and SMTP_FROM")
    leaderboard = Leaderboard(hub_state.redis)
    set_leaderboard(leaderboard)  # profiles read live ranks from it
    set_active_board(ActiveBoard(hub_state.redis))  # which board (vanilla / RX / AP) each player is on
    score_worker.leaderboard = leaderboard
    score_worker.start()
    rank_snapshotter = RankHistorySnapshotter(async_session_maker)
    rank_snapshotter.start()
    logger.info("Score statistics worker started")

    yield

    # Shutdown
    logger.info("Shutting down py-lazer-server...")
    await rank_snapshotter.stop()
    await score_worker.stop()
    set_leaderboard(None)
    logger.info("Score statistics worker stopped")
    await close_hub_state_service()
    logger.info("Redis hub state service closed")
    await close_db()
    logger.info("Database connections closed")


# Create FastAPI application
app = FastAPI(
    title="py-lazer-server",
    description="Python implementation of osu! lazer server",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/api/docs" if debug else None,
    redoc_url="/api/redoc" if debug else None,
    redirect_slashes=False,  # Don't redirect /me/ to /me - loses auth headers
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=[website_origin] if settings.server_mode == "production" else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API routes
app.add_middleware(PublicHTTPMiddleware)
app.include_router(operations_router)
app.include_router(api_v2_router)
app.include_router(news_pages)
app.include_router(discussion_pages)
app.include_router(moderation_pages)
app.include_router(verification_pages)
app.include_router(wiki_pages)

# Include root registration endpoint for osu! compatibility (/users)
app.include_router(root_registration_router, tags=["Users"])
app.include_router(assets_router, tags=["Assets"])

# Also include OAuth at root level (osu! client expects /oauth/token, not /api/v2/oauth/token)
app.include_router(oauth_router, tags=["OAuth"])

# Include SignalR hub endpoints at root level
app.include_router(metadata_admin_router, tags=["SignalR"])
if settings.use_external_metadata:
    logger.info("Metadata hub is served by the external service; /metadata is not mounted here")
else:
    app.include_router(metadata_router, tags=["SignalR"])
if settings.use_external_spectator:
    logger.info("Spectator is served by the external service; /spectator is not mounted here")
else:
    app.include_router(spectator_router, tags=["SignalR"])
if settings.use_external_multiplayer:
    logger.info("Realtime multiplayer is served by the external service; /multiplayer is not mounted here")
else:
    app.include_router(multiplayer_router, tags=["SignalR"])

# Persistence API for the external multiplayer service (disabled unless INTERNAL_API_KEY is set)
app.include_router(internal_multiplayer_router, tags=["Internal"])
app.include_router(internal_matchmaking_router, tags=["Internal"])
app.include_router(internal_spectator_router, tags=["Internal"])
app.include_router(internal_metadata_router, tags=["Internal"])

@app.exception_handler(OsuError)
async def custom_handler(request: Request, exc: OsuError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.code,
        content={
            "error": exc.error,
            "hint": exc.hint,
            "message": exc.message
        }
    )

@app.get("/")
async def root() -> dict:
    """Root endpoint."""
    return {
        "name": "py-lazer-server",
        "version": "0.1.0",
        "status": "running",
    }


@app.get("/health")
async def health() -> dict:
    """Health check endpoint."""
    if settings.use_external_metadata:
        from app.services.metadata_client import online_users

        return {"status": "healthy", "online_users": await online_users()}
    return {
        "status": "healthy",
        "online_users": get_online_count(),
    }


@app.get("/api/v2/changelog/builds")
async def get_builds() -> dict:
    """Get available client builds (required for client startup)."""
    return {
        "builds": [
            {
                "id": 1,
                "version": "2024.101.0",
                "display_version": "2024.101.0",
                "users": 0,
                "created_at": "2024-01-01T00:00:00Z",
                "update_stream": {
                    "id": 1,
                    "name": "lazer",
                    "display_name": "lazer",
                    "is_featured": True,
                },
            },
        ],
        "search": {"stream": "lazer", "limit": 1},
    }


@app.get("/api/v2/seasonal-backgrounds")
async def get_seasonal_backgrounds() -> dict:
    """Get seasonal backgrounds."""
    # ends_at must be a valid ISO 8601 datetime - C# DateTimeOffset can't be null
    return {"backgrounds": [], "ends_at": "2099-12-31T23:59:59+00:00"}


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Global exception handler."""
    logger.exception(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "message": (
                str(exc) if debug else "An internal server error occurred"
            ),
        },
    )


# Main entry point
def create_app() -> FastAPI:
    """Create the ASGI application."""
    setup_logger()
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=debug,
        log_config=LOGGING_CONFIG,
        ssl_keyfile=settings.ssl_keyfile if settings.ssl else None,
        ssl_certfile=settings.ssl_certfile if settings.ssl else None,
        proxy_headers=True,  # behind nginx / Cloudflare: trust X-Forwarded-* for client IP and scheme
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
