"""User endpoints."""

from fastapi import APIRouter
from fastapi import Form
from fastapi import Query
from fastapi import status
from fastapi.responses import JSONResponse
import logging
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from sqlalchemy import and_

from app.api.deps import CurrentUser
from app.api.deps import DbSession
from app.api.v2.live_ranks import with_live_ranks
from app.api.v2.live_ranks import with_live_ranks_many
from app.api.v2.live_ranks import with_medals
from app.api.v2.schemas import RankHistoryResponse, UserLookupResponse
from app.api.v2.schemas import HistoryCount
from app.api.v2.schemas import RankHighest
from app.api.v2.schemas import UserCompact
from app.api.v2.schemas import UserResponse
from app.api.v2.schemas import UserStatisticsResponse
from app.core.error import OsuError
from app.models.user import GameMode
from app.models.user import User
from app.models.score import Score
from app.models.legacy import MatchmakingUserEloHistory
from app.models.user import UserRankHistory
from app.models.user import UserRelation
from app.services.user_service import create_user
from app.services.user_service import get_user_by_email
from app.services.user_service import get_user_by_username
from app.services.active_board import get_active_board
from app.services.matchmaking_profile import matchmaking_stats
from app.services.progression import profile_progression
from app.services.variant import Variant
from app.services.variant import parse_variant
from app.services.variant import supports_variant

router = APIRouter()
root_registration_router = APIRouter()


def _is_valid_email(email: str) -> bool:
    """Basic email validation for registration contract."""
    if "@" not in email:
        return False

    local, _, domain = email.partition("@")
    return bool(local and domain and "." in domain and not domain.startswith(".") and not domain.endswith("."))


def _form_error_response(errors: dict[str, list[str]]) -> JSONResponse:
    """Return field validation errors in osu!web-compatible shape."""
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"form_error": {"user": errors}},
    )


async def _register_user_impl(
    db: DbSession,
    username: str,
    user_email: str,
    password: str,
) -> JSONResponse:
    """Register a user using Rails-style form fields and error contract."""
    errors: dict[str, list[str]] = {}

    if not _is_valid_email(user_email):
        errors["user_email"] = ["Email is invalid"]

    if len(password) < 6:
        errors["password"] = ["Password too short"]

    if await get_user_by_username(db, username) is not None:
        errors["username"] = ["Username already taken"]

    if errors:
        return _form_error_response(errors)

    try:
        if await get_user_by_email(db, user_email) is not None:
            return _form_error_response({"user_email": ["Email is invalid"]})

        await create_user(db, username=username, email=user_email, password=password)
        return JSONResponse(status_code=status.HTTP_200_OK, content={})
    except IntegrityError as exc:
        await db.rollback()

        error_text = str(exc.orig).lower() if exc.orig is not None else str(exc).lower()
        db_errors: dict[str, list[str]] = {}

        if "username" in error_text:
            db_errors["username"] = ["Username already taken"]

        if "email" in error_text:
            db_errors["user_email"] = ["Email is invalid"]

        if db_errors:
            return _form_error_response(db_errors)

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "Something went wrong"},
        )
    except Exception:
        await db.rollback()
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "Something went wrong"},
        )


@router.post("/users")
async def register_user(
    db: DbSession,
    username: str = Form(..., alias="user[username]"),
    user_email: str = Form(..., alias="user[user_email]"),
    password: str = Form(..., alias="user[password]"),
) -> JSONResponse:
    """Register a new user via /api/v2/users."""
    return await _register_user_impl(db, username, user_email, password)


@root_registration_router.post("/users")
async def register_user_root(
    db: DbSession,
    username: str = Form(..., alias="user[username]"),
    user_email: str = Form(..., alias="user[user_email]"),
    password: str = Form(..., alias="user[password]"),
) -> JSONResponse:
    """Register a new user via root /users endpoint."""
    return await _register_user_impl(db, username, user_email, password)


def _mode_to_string(mode: GameMode) -> str:
    """Convert GameMode enum to string."""
    return {
        GameMode.OSU: "osu",
        GameMode.TAIKO: "taiko",
        GameMode.CATCH: "fruits",
        GameMode.MANIA: "mania",
    }.get(mode, "osu")


def _string_to_mode(mode: str) -> GameMode | None:
    """Convert string to GameMode enum."""
    return {
        "osu": GameMode.OSU,
        "taiko": GameMode.TAIKO,
        "fruits": GameMode.CATCH,
        "mania": GameMode.MANIA,
    }.get(mode)


def _get_user_statistics(
    user: User,
    mode: GameMode,
    variant: Variant = Variant.VANILLA,
) -> UserStatisticsResponse:
    """Get user statistics for a specific mode and board (vanilla, Relax or Autopilot)."""
    mode_str = _mode_to_string(mode)

    for stats in user.statistics:
        if stats.mode == mode and int(stats.variant or 0) == int(variant):
            # User is ranked if they have a global rank
            is_ranked = stats.global_rank is not None

            # Only provide rank_history if user is ranked
            # If is_ranked is True but rank_history is None, the client will show loading
            rank_history = None
            if is_ranked:
                # Provide empty history for now (no historical data yet)
                rank_history = RankHistoryResponse(mode=mode_str, data=[])

            return UserStatisticsResponse(
                ranked_score=stats.ranked_score,
                total_score=stats.total_score,
                pp=stats.pp,
                global_rank=stats.global_rank,
                global_rank_percent=None,  # Would need total player count to calculate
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

    # Return unranked stats for users with no statistics
    return UserStatisticsResponse(
        is_ranked=False,
        rank_history=None,
    )


def _user_to_response(
    user: User,
    mode: GameMode | None = None,
    variant: Variant = Variant.VANILLA,
) -> UserResponse:
    """Convert User model to UserResponse."""
    mode = mode or user.playmode
    stats = _get_user_statistics(user, mode, variant)

    return UserResponse(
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
    )


logger = logging.getLogger(__name__)

_RECENT_WINDOW =timedelta(hours=24)


async def with_profile_extras(
    response: UserResponse,
    user: User,
    mode: GameMode,
    db: AsyncSession,
    variant: Variant = Variant.VANILLA,
) -> UserResponse:
    """Add what the profile page needs beyond the statistics: tab counts, play history, best rank, per-mode stats."""
    try:
        board_filter = Score.variant == int(variant)
        mode_filter = and_(Score.user_id == user.id, Score.ruleset_id == int(mode))

        best = await db.scalar(
            select(func.count()).select_from(Score).where(
                mode_filter, board_filter, Score.passed.is_(True), Score.ranked.is_(True),
            ),
        )
        from app.api.v2.scores import first_place_condition

        firsts = await db.scalar(
            select(func.count()).select_from(Score).where(mode_filter, board_filter, first_place_condition()),
        )
        recent = await db.scalar(
            select(func.count()).select_from(Score).where(
                mode_filter, Score.ended_at >= datetime.now(UTC) - _RECENT_WINDOW,
            ),
        )
        maps = await db.scalar(
            select(func.count(func.distinct(Score.beatmap_id))).where(mode_filter),
        )

        monthly: dict[date, int] = {}
        for (ended_at,) in await db.execute(select(Score.ended_at).where(mode_filter, Score.ended_at.is_not(None))):
            month = date(ended_at.year, ended_at.month, 1)
            monthly[month] = monthly.get(month, 0) + 1

        highest = None
        if variant == Variant.VANILLA:
            row = (
                await db.execute(
                    select(UserRankHistory.rank, UserRankHistory.day)
                    .where(UserRankHistory.user_id == user.id, UserRankHistory.mode == int(mode))
                    .order_by(UserRankHistory.rank, UserRankHistory.day.desc())
                    .limit(1),
                )
            ).first()
            if row is not None:
                highest = RankHighest(rank=row[0], updated_at=datetime(row[1].year, row[1].month, row[1].day, tzinfo=UTC))

        rulesets = {
            _mode_to_string(m): _get_user_statistics(user, m, variant if supports_variant(m, variant) else Variant.VANILLA)
            for m in GameMode
        }
    except Exception:
        logger.warning("Could not build profile extras of user %s", user.id, exc_info=True)
        return response

    return response.model_copy(update={
        **await profile_progression(db, user, mode),
        "scores_best_count": best or 0,
        "scores_first_count": firsts or 0,
        "scores_recent_count": recent or 0,
        "beatmap_playcounts_count": maps or 0,
        "monthly_playcounts": [HistoryCount(start_date=m, count=c) for m, c in sorted(monthly.items())],
        "rank_highest": highest,
        "statistics_rulesets": rulesets,
        "matchmaking_stats": await matchmaking_stats(db, user.id),
    })


def _normalize_user_lookup_ids(values: list[str]) -> tuple[list[int], list[str], list[tuple[str, int | str]]]:
    """Split user lookup values into numeric IDs and usernames."""
    numeric_ids: list[int] = []
    usernames: list[str] = []
    requested_values: list[tuple[str, int | str]] = []

    for value in values:
        normalized_value = value.strip()

        if normalized_value.isdigit():
            user_id = int(normalized_value)
            numeric_ids.append(user_id)
            requested_values.append(("id", user_id))
        else:
            usernames.append(normalized_value)
            requested_values.append(("username", normalized_value))

    return numeric_ids, usernames, requested_values


@router.get("/users/")
async def get_user_by_id(
    db: DbSession,
    ids: list[str] = Query(..., description="User IDs or usernames", alias="ids[]"),
) -> dict[str, list[UserResponse]]:
    """Get a user by ID or username."""
    if len(ids) > 50:
        raise OsuError(
            code=status.HTTP_400_BAD_REQUEST,
            error="Too many IDs",
            message="Maximum 50 IDs allowed",
        )
    numeric_ids, usernames, requested_values = _normalize_user_lookup_ids(ids)

    query = select(User)
    if numeric_ids and usernames:
        query = query.where(or_(User.id.in_(numeric_ids), User.username.in_(usernames)))
    elif numeric_ids:
        query = query.where(User.id.in_(numeric_ids))
    elif usernames:
        query = query.where(User.username.in_(usernames))

    result = await db.execute(query)
    users = result.scalars().all()
    users_by_id = {user.id: user for user in users}
    users_by_username = {user.username: user for user in users}

    resolved_users: list[User] = []
    for lookup_type, lookup_value in requested_values:
        if lookup_type == "id":
            user = users_by_id.get(lookup_value)
        else:
            user = users_by_username.get(lookup_value)

        if user is None:
            raise OsuError(
                code=status.HTTP_404_NOT_FOUND,
                error="User not found",
                message="One or more users not found",
            )

        resolved_users.append(user)

    if len(resolved_users) != len(ids):
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="One or more users not found",
        )

    items = [(_user_to_response(u), u, u.playmode) for u in resolved_users]
    return {"users": await with_live_ranks_many(items, db)}


@router.get("/users/lookup/", response_model=UserLookupResponse, include_in_schema=False)
@router.get("/users/lookup", response_model=UserLookupResponse, include_in_schema=False)
async def lookup_user(
    db: DbSession,
    id: int | None = Query(None),
    username: str | None = Query(None),
    ids_bracket: list[int] = Query(default_factory=list, alias="ids[]"),
    ids: list[int] = Query(default_factory=list),
) -> UserLookupResponse:
    """Lookup users by ID or username. The client batches ids (``ids[]=2&ids[]=3``): every one is returned."""
    requested_ids = list(dict.fromkeys([*([id] if id is not None else []), *ids_bracket, *ids]))

    if requested_ids:
        result = await db.execute(select(User).where(User.id.in_(requested_ids)))
        found = {u.id: u for u in result.scalars().all()}
        # Keep the order of the request; a user that does not exist is simply missing from the answer.
        users = [found[i] for i in requested_ids if i in found]
    elif username:
        result = await db.execute(select(User).where(User.username == username))
        users = list(result.scalars().all())
    else:
        raise OsuError(
            code=status.HTTP_400_BAD_REQUEST,
            error="Must provide id or username",
            message="Must provide id or username",
        )

    if not users:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    return UserLookupResponse(
        users=[
            UserCompact(
                id=user.id,
                username=user.username,
                avatar_url=user.avatar_url,
                country_code=user.country_acronym,
                is_active=user.is_active,
                is_bot=user.is_bot,
                is_supporter=user.is_supporter,
            )
            for user in users
        ]
    )


@router.get("/users/{user_id}/matchmaking/{pool_id}/history")
async def get_matchmaking_history(
    db: DbSession,
    user_id: int,
    pool_id: int,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=100),
) -> dict:
    history = MatchmakingUserEloHistory
    query = select(history).where(history.user_id == user_id, history.pool_id == pool_id)
    if before is not None:
        query = query.where(history.id < before)
    rows = (await db.scalars(query.order_by(history.id.desc()).limit(limit + 1))).all()
    return {
        "history": [{
            "id": row.id, "room_id": row.room_id, "result": row.result, "created_at": row.created_at,
            "elo_before": row.elo_before, "elo_after": row.elo_after,
        } for row in rows[:limit]],
        "next_before": rows[limit - 1].id if len(rows) > limit else None,
    }


@router.get("/users/{user_id}", response_model=UserResponse)
@router.get("/users/{user_id}/", response_model=UserResponse, include_in_schema=False)
async def get_user(
    db: DbSession,
    user_id: int | str,
    key: str | None = Query(None, description="Lookup type: id, username"),
) -> UserResponse:
    """Get a user by ID or username."""
    # Determine lookup method
    if key == "username" or (isinstance(user_id, str) and not user_id.isdigit()):
        result = await db.execute(select(User).where(User.username == str(user_id)))
    else:
        uid = int(user_id) if isinstance(user_id, str) else user_id
        result = await db.execute(select(User).where(User.id == uid))

    user = result.scalar_one_or_none()

    if not user:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    board = await get_active_board().get(user.id)
    if not supports_variant(user.playmode, board):
        board = Variant.VANILLA
    response = await with_live_ranks(_user_to_response(user, None, board), user, user.playmode, db, board)
    response = await with_medals(response, db)
    return await with_profile_extras(response, user, user.playmode, db, board)


@router.get("/users/{user_id}/{mode}", response_model=UserResponse)
async def get_user_mode(
    db: DbSession,
    user_id: int | str,
    mode: str,
    key: str | None = Query(None),
    variant: str | None = Query(None, description="vanilla, rx or ap"),
) -> UserResponse:
    """Get a user by ID or username with specific mode statistics (from one board)."""
    # Determine lookup method
    if key == "username" or (isinstance(user_id, str) and not user_id.isdigit()):
        result = await db.execute(select(User).where(User.username == str(user_id)))
    else:
        uid = int(user_id) if isinstance(user_id, str) else user_id
        result = await db.execute(select(User).where(User.id == uid))

    user = result.scalar_one_or_none()

    if not user:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    mode_enum = _string_to_mode(mode)
    if mode_enum is None:
        raise OsuError(
            code=status.HTTP_400_BAD_REQUEST,
            error=f"Invalid ruleset: {mode}",
            message=f"Invalid ruleset: {mode}",
        )

    board = parse_variant(variant) if variant else await get_active_board().get(user.id)
    if not supports_variant(mode_enum, board):
        board = Variant.VANILLA
    response = await with_live_ranks(_user_to_response(user, mode_enum, board), user, mode_enum, db, board)
    response = await with_medals(response, db)
    return await with_profile_extras(response, user, mode_enum, db, board)


@router.post("/users/{user_id}/block")
async def block_user(
    user_id: int,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    """Block a user."""
    # Can't block yourself
    if user_id == user.id:
        raise OsuError(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            error="Cannot block yourself",
            message="Cannot block yourself",
        )

    # Check if target user exists and is active
    target = await db.get(User, user_id)
    if not target or not target.is_active:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    # Check block limit
    block_count_result = await db.execute(
        select(UserRelation).where(
            and_(
                UserRelation.user_id == user.id,
                UserRelation.foe == True,  # noqa: E712
            ),
        ),
    )
    block_count = len(block_count_result.fetchall())

    if block_count >= user.max_blocks:
        raise OsuError(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            error=f"Block limit reached ({user.max_blocks})",
            message=f"Block limit reached ({user.max_blocks})",
        )

    # Check if relation already exists
    existing = await db.execute(
        select(UserRelation).where(
            and_(
                UserRelation.user_id == user.id,
                UserRelation.target_id == user_id,
            ),
        ),
    )
    relation = existing.scalar_one_or_none()

    if relation:
        if relation.foe:
            raise OsuError(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                error="Already blocking this user",
                message="Already blocking this user",
            )
        # Was friend, now becoming blocked - remove friend, add block
        relation.friend = False
        relation.foe = True
    else:
        relation = UserRelation(
            user_id=user.id,
            target_id=user_id,
            friend=False,
            foe=True,
        )
        db.add(relation)

    await db.commit()
    return {}


@router.delete("/users/{user_id}/block")
async def unblock_user(
    user_id: int,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    """Unblock a user."""
    # Find the relation
    result = await db.execute(
        select(UserRelation).where(
            and_(
                UserRelation.user_id == user.id,
                UserRelation.target_id == user_id,
                UserRelation.foe == True,  # noqa: E712
            ),
        ),
    )
    relation = result.scalar_one_or_none()

    if not relation:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Block not found",
            message="Block not found",
        )

    # If they're also a friend, just remove block status; otherwise delete
    if relation.friend:
        relation.foe = False
    else:
        await db.delete(relation)

    await db.commit()
    return {}
