"""Current user (/me) endpoints."""

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Response
from pydantic import BaseModel
from fastapi import Query
from sqlalchemy import select

from app.api.deps import CurrentUser
from app.api.deps import DbSession
from app.api.v2.live_ranks import with_live_ranks
from app.api.v2.live_ranks import with_medals
from app.api.v2.schemas import RankHistoryResponse
from app.api.v2.schemas import UserResponse
from app.api.v2.schemas import UserStatisticsResponse
from app.models.user import GameMode
from app.models.user import UserBadge
from app.models.user import UserBeatmapFavorite
from app.services.active_board import get_active_board
from app.services.matchmaking_profile import matchmaking_stats
from app.services.progression import profile_progression
from app.services.variant import Variant
from app.services.variant import parse_variant
from app.services.variant import supports_variant

router = APIRouter()


def _mode_to_string(mode: GameMode) -> str:
    """Convert GameMode enum to string."""
    return {
        GameMode.OSU: "osu",
        GameMode.TAIKO: "taiko",
        GameMode.CATCH: "fruits",
        GameMode.MANIA: "mania",
    }.get(mode, "osu")


def _get_user_statistics(
    user: CurrentUser,
    mode: GameMode,
    variant: Variant = Variant.VANILLA,
) -> UserStatisticsResponse:
    """Get user statistics for a specific mode and board."""
    mode_str = _mode_to_string(mode)

    for stats in user.statistics:
        if stats.mode == mode and int(stats.variant or 0) == int(variant):
            # User is ranked if they have a global rank
            is_ranked = stats.global_rank is not None

            # Only provide rank_history if user is ranked
            rank_history = None
            if is_ranked:
                rank_history = RankHistoryResponse(mode=mode_str, data=[])

            return UserStatisticsResponse(
                ranked_score=stats.ranked_score,
                total_score=stats.total_score,
                pp=stats.pp,
                global_rank=stats.global_rank,
                global_rank_percent=None,
                country_rank=stats.country_rank,
                is_ranked=is_ranked,
                rank_history=rank_history,
                hit_accuracy=stats.hit_accuracy,
                play_count=stats.play_count,
                play_time=stats.play_time,
                total_hits=stats.total_hits,
                maximum_combo=stats.maximum_combo,
                replays_watched=stats.replays_watched,
                grade_counts={
                    "ss": stats.grade_ss,
                    "ssh": stats.grade_ssh,
                    "s": stats.grade_s,
                    "sh": stats.grade_sh,
                    "a": stats.grade_a,
                },
                level={
                    "current": stats.level,
                    "progress": stats.level_progress,
                },
            )

    # Return unranked stats if none found
    return UserStatisticsResponse(
        is_ranked=False,
        rank_history=None,
    )


@router.get("/me", response_model=UserResponse)
@router.get("/me/", response_model=UserResponse, include_in_schema=False)
async def get_current_user(user: CurrentUser, db: DbSession) -> UserResponse:
    """Get the current authenticated user's profile."""
    mode = user.playmode
    board = await get_active_board().get(user.id)
    if not supports_variant(mode, board):
        board = Variant.VANILLA
    stats = _get_user_statistics(user, mode, board)

    response = UserResponse(
        id=user.id,
        username=user.username,
        avatar_url=user.avatar_url,
        cover_url=user.cover_url,
        country_code=user.country_acronym,
        title=user.title,
        playmode=_mode_to_string(mode),
        playstyle=user.playstyle.split(",") if user.playstyle else None,
        is_active=user.is_active,
        is_bot=user.is_bot,
        is_supporter=user.is_supporter,
        is_restricted=user.is_restricted,
        join_date=user.created_at,
        last_visit=user.last_visit,
        statistics=stats,
        matchmaking_stats=await matchmaking_stats(db, user.id),
    )
    response = response.model_copy(update=await profile_progression(db, user, mode))
    return await with_medals(await with_live_ranks(response, user, mode, db, board), db)


@router.get("/me/beatmapset-favourites")  # before /me/{mode}, which would take it
async def my_favourite_beatmapsets(db: DbSession, user: CurrentUser) -> dict[str, list[int]]:
    """The ids of the beatmapsets the user favourited; the client uses them to mark the hearts."""
    result = await db.execute(
        select(UserBeatmapFavorite.beatmapset_id)
        .where(UserBeatmapFavorite.user_id == user.id)
        .order_by(UserBeatmapFavorite.created_at.desc()),
    )
    return {"beatmapset_ids": list(result.scalars().all())}


class BadgePinRequest(BaseModel):
    image: str | None


@router.put("/me/pinned-badge", status_code=204)
async def set_pinned_badge(body: BadgePinRequest, user: CurrentUser, db: DbSession) -> Response:
    if body.image is not None and await db.get(UserBadge, (user.id, body.image)) is None:
        raise HTTPException(404, "Badge not found")
    user.pinned_badge = body.image
    return Response(status_code=204)


@router.get("/me/{mode}", response_model=UserResponse)
async def get_current_user_mode(
    user: CurrentUser,
    db: DbSession,
    mode: str,
    variant: str | None = Query(None, description="vanilla, rx or ap"),
) -> UserResponse:
    """Get the current authenticated user's profile for a specific mode."""
    mode_enum = {
        "osu": GameMode.OSU,
        "taiko": GameMode.TAIKO,
        "fruits": GameMode.CATCH,
        "mania": GameMode.MANIA,
    }.get(mode, GameMode.OSU)

    board = parse_variant(variant) if variant else await get_active_board().get(user.id)
    if not supports_variant(mode_enum, board):
        board = Variant.VANILLA
    stats = _get_user_statistics(user, mode_enum, board)

    response = UserResponse(
        id=user.id,
        username=user.username,
        avatar_url=user.avatar_url,
        cover_url=user.cover_url,
        country_code=user.country_acronym,
        title=user.title,
        playmode=mode,
        playstyle=user.playstyle.split(",") if user.playstyle else None,
        is_active=user.is_active,
        is_bot=user.is_bot,
        is_supporter=user.is_supporter,
        is_restricted=user.is_restricted,
        join_date=user.created_at,
        last_visit=user.last_visit,
        statistics=stats,
        matchmaking_stats=await matchmaking_stats(db, user.id),
    )
    response = response.model_copy(update=await profile_progression(db, user, mode_enum))
    return await with_medals(await with_live_ranks(response, user, mode_enum, db, board), db)
