"""API v2 module - osu! lazer compatible endpoints."""

from fastapi import APIRouter

from app.api.v2 import (
    beatmaps,
    blocks,
    chat,
    comments,
    friends,
    me,
    moderation,
    news,
    notifications,
    oauth,
    pp,
    profile_assets,
    rankings,
    rooms,
    scores,
    spotlights,
    tags,
    teams,
    user_activity,
    user_beatmaps,
    user_scores,
    users,
    verification,
    wiki,
)

router = APIRouter(prefix="/api/v2")

router.include_router(oauth.router, tags=["OAuth"])
router.include_router(me.router, tags=["Me"])
router.include_router(profile_assets.router, tags=["Me"])
router.include_router(user_activity.router, tags=["User Activity"])  # before users: /users/{id}/{mode} would eat it
router.include_router(users.router, tags=["Users"])
router.include_router(spotlights.router, tags=["Spotlights"])
router.include_router(rankings.router, tags=["Rankings"])
router.include_router(pp.router, tags=["PP"])
router.include_router(user_beatmaps.router, tags=["User Beatmaps"])
router.include_router(user_scores.router, tags=["User Scores"])
router.include_router(beatmaps.router, tags=["Beatmaps"])
router.include_router(scores.router, tags=["Scores"])
router.include_router(rooms.router, tags=["Multiplayer"])
router.include_router(chat.router, tags=["Chat"])
router.include_router(notifications.router, tags=["Notifications"])
router.include_router(friends.router, tags=["Friends"])
router.include_router(blocks.router, tags=["Blocks"])
router.include_router(tags.router, tags=["Tags"])

router.include_router(comments.router, tags=["Comments"])
router.include_router(news.router, tags=["News"])
router.include_router(teams.router, tags=["Teams"])
router.include_router(moderation.router, tags=["Moderation"])
router.include_router(verification.router, tags=["Email"])
router.include_router(wiki.router, tags=["Wiki"])
