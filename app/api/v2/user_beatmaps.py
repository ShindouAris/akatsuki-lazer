"""User beatmaps endpoints."""

from fastapi import APIRouter, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import desc, func, select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession
from app.api.v2.beatmaps import _beatmap_to_compact, _beatmapset_to_compact, _beatmapset_to_response
from app.api.v2.schemas import BeatmapsetResponse, UserMostPlayedResponse
from app.core.error import OsuError
from app.models.beatmap import Beatmap, BeatmapSet, BeatmapStatus
from app.models.score import Score
from app.models.user import User, UserBeatmapFavorite

router = APIRouter()


@router.get("/users/{user_id}/beatmapsets/{type}", response_model=list[BeatmapsetResponse])
async def get_user_beatmaps(
    db: DbSession,
    user_id: int,
    type: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[BeatmapsetResponse] | JSONResponse:
    """Get user's beatmapsets by type (favourite, ranked, loved, pending, graveyard).

    Args:
        user_id: ID of the user
        type: One of: favourite, ranked, loved, pending, graveyard
        limit: Number of results (1-100, default 50)
        offset: Number of results to skip

    Returns:
        List of beatmapsets
    """
    # Verify user exists
    user = await db.get(User, user_id)
    if not user:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    # Map type to status or query
    type_lower = type.lower()

    if type_lower in {"nominated", "guest"}:  # asked by the profile page; this server has neither
        return []

    if type_lower == "most_played":
        play_count = func.count(Score.id).label("play_count")

        top_played = (
            select(Score.beatmap_id, play_count)
            .where(Score.user_id == user_id)
            .group_by(Score.beatmap_id)
            .order_by(play_count.desc())
            .limit(limit)
            .offset(offset)
            .subquery()
        )

        stmt = (
            select(Beatmap, BeatmapSet, top_played.c.play_count)
            .join(top_played, Beatmap.id == top_played.c.beatmap_id)
            .join(BeatmapSet, Beatmap.beatmapset_id == BeatmapSet.id)
            .order_by(top_played.c.play_count.desc())
        )

        rows = (await db.execute(stmt)).all()

        return JSONResponse([
            UserMostPlayedResponse(
                beatmap_id=beatmap.id,
                beatmapset_id=beatmap.beatmapset_id,
                count=count,
                beatmap=_beatmap_to_compact(beatmap),
                beatmapset=_beatmapset_to_compact(beatmapset),
            ).model_dump(mode="json")
            for beatmap, beatmapset, count in rows
        ])

    status_map = {
        "ranked": BeatmapStatus.RANKED,
        "loved": BeatmapStatus.LOVED,
        "pending": BeatmapStatus.PENDING,
        "graveyard": BeatmapStatus.GRAVEYARD,
    }

    stmt = select(BeatmapSet).options(
        selectinload(BeatmapSet.beatmaps)
    )

    if type_lower == "favourite":
        stmt = (
            stmt.join(
                UserBeatmapFavorite,
                BeatmapSet.id == UserBeatmapFavorite.beatmapset_id,
            )
            .where(UserBeatmapFavorite.user_id == user_id)
            .order_by(desc(UserBeatmapFavorite.created_at))
        )
    elif type_lower in status_map:
        stmt = (
            stmt.where(
                BeatmapSet.user_id == user_id,
                BeatmapSet.status == status_map[type_lower],
            )
            .order_by(desc(BeatmapSet.last_updated))
        )
    else:
        message = (
            f"Invalid type: {type_lower}. "
            "Must be one of: favourite, ranked, loved, pending, graveyard"
        )
        raise OsuError(
            code=status.HTTP_400_BAD_REQUEST,
            error=message,
            message=message,
        )

    result = await db.execute(stmt.limit(limit).offset(offset))

    return [_beatmapset_to_response(beatmapset) for beatmapset in result.scalars().all()]
