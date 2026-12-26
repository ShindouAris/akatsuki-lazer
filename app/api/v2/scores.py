"""Score endpoints."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, Request, Response, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased, selectinload

from app.api.deps import ActiveUser, DbSession, OptionalUser
from app.api.hubs.metadata import send_multiplayer_room_score_set
from app.api.v2.schemas import (
    BeatmapCompact,
    ModResponse,
    ScoreResponse,
    ScoreSubmissionRequest,
    UserCompact,
)
from app.core.config import get_settings
from app.core.error import OsuError
from app.models.beatmap import Beatmap, BeatmapStatus
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerScore
from app.models.score import Score, ScoreToken
from app.models.user import GameMode, User
from app.protocol.models import MultiplayerRoomScoreSetEvent
from app.services.progression import scheduled_playlist_accepts_scores
from app.services.active_board import get_active_board
from app.services.beatmaps import BeatmapService
from app.services.hub_state import get_hub_state_service
from app.services.pp import PPService, apply_pp_cap, pp_mods_bitwise
from app.services.replay import ReplayStorageService
from app.services.score_stats import PERFORMANCE_STATUSES
from app.services.score_worker import get_score_worker
from app.services.variant import Variant, board_for_request, supports_variant, variant_for_mods

router = APIRouter()
logger = logging.getLogger(__name__)


def _mode_to_string(mode: GameMode) -> str:
    """Convert GameMode enum to string."""
    return {
        GameMode.OSU: "osu",
        GameMode.TAIKO: "taiko",
        GameMode.CATCH: "fruits",
        GameMode.MANIA: "mania",
    }.get(mode, "osu")


def _normalize_to_utc(value: datetime | None) -> datetime | None:
    """Normalize incoming datetimes to UTC-aware values."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _create_multiplayer_room_score_event(
    db: DbSession,
    token: ScoreToken,
    score: Score,
) -> MultiplayerRoomScoreSetEvent | None:
    """Create multiplayer score linkage and return a metadata room event payload."""
    if token.playlist_item_id is None or score.id is None:
        return None

    playlist_result = await db.execute(
        select(MultiplayerPlaylistItem.room_id).where(MultiplayerPlaylistItem.id == token.playlist_item_id),
    )
    room_id = playlist_result.scalar_one_or_none()
    if room_id is None:
        return None

    multiplayer_score = MultiplayerScore(
        room_id=int(room_id),
        playlist_item_id=int(token.playlist_item_id),
        user_id=int(score.user_id),
        score_id=int(score.id),
        total_score=int(score.total_score),
        accuracy=float(score.accuracy),
        pp=score.pp,
        max_combo=int(score.max_combo),
        rank=score.rank,
        passed=bool(score.passed),
    )
    db.add(multiplayer_score)
    await db.flush()

    if not score.passed:
        return None

    best_score_result = await db.execute(
        select(MultiplayerScore.score_id)
        .where(
            MultiplayerScore.playlist_item_id == token.playlist_item_id,
            MultiplayerScore.user_id == score.user_id,
            MultiplayerScore.passed.is_(True),
        )
        .order_by(MultiplayerScore.total_score.desc(), MultiplayerScore.score_id.desc())
        .limit(1),
    )
    best_score_id = best_score_result.scalar_one_or_none()

    new_rank: int | None = None
    if best_score_id == score.id:
        rank_result = await db.execute(
            select(func.count(MultiplayerScore.id) + 1)
            .where(
                MultiplayerScore.playlist_item_id == token.playlist_item_id,
                MultiplayerScore.passed.is_(True),
                MultiplayerScore.total_score > score.total_score,
            ),
        )
        rank_value = rank_result.scalar_one_or_none()
        if rank_value is not None:
            new_rank = int(rank_value)

    return MultiplayerRoomScoreSetEvent(
        room_id=int(room_id),
        playlist_item_id=int(token.playlist_item_id),
        score_id=int(score.id),
        user_id=int(score.user_id),
        total_score=int(score.total_score),
        new_rank=new_rank,
    )


def first_place_condition():
    """Passed, ranked scores that are the best on their beatmap and board (ties count as first)."""
    other = aliased(Score)
    best = (
        select(func.max(other.total_score))
        .join(User, User.id == other.user_id)
        .where(
            User.is_restricted.is_(False),
            other.beatmap_id == Score.beatmap_id,
            other.variant == Score.variant,
            other.passed.is_(True),
            other.ranked.is_(True),
        )
        .correlate(Score)
        .scalar_subquery()
    )
    return and_(Score.passed.is_(True), Score.ranked.is_(True), Score.total_score >= best)


def _score_to_response(
    score: Score,
    include_user: bool = True,
    include_beatmap: bool = False,
    rank_global: int | None = None,
) -> ScoreResponse:
    """Convert Score model to ScoreResponse."""
    # Parse data JSON column (contains mods, statistics, maximum_statistics, total_score_without_mods)
    data = json.loads(score.data) if score.data else {}
    mods = data.get("mods", [])
    stats = data.get("statistics", {})
    max_stats = data.get("maximum_statistics", {})

    user_compact = None
    if include_user and score.user:
        user_compact = UserCompact(
            id=score.user.id,
            username=score.user.username,
            avatar_url=score.user.avatar_url,
            country_code=score.user.country_acronym,  # Map to API field name
            is_active=score.user.is_active,
            is_bot=score.user.is_bot,
            is_supporter=score.user.is_supporter,
        )

    beatmap_compact = None
    beatmapset_compact = None
    if include_beatmap and score.beatmap:
        from app.api.v2.beatmaps import _beatmap_to_compact, _beatmapset_to_compact

        beatmap_compact = _beatmap_to_compact(score.beatmap)
        beatmapset = score.beatmap.__dict__.get("beatmapset")  # only when the query loaded it
        beatmapset_compact = _beatmapset_to_compact(beatmapset) if beatmapset is not None else None

    return ScoreResponse(
        id=score.id,
        user_id=score.user_id,
        beatmap_id=score.beatmap_id,
        ruleset_id=score.ruleset_id,
        total_score=score.total_score,
        accuracy=score.accuracy,
        pp=score.pp,
        max_combo=score.max_combo,
        rank=score.rank,
        passed=score.passed,
        ranked=score.ranked,
        mods=[ModResponse(acronym=m.get("acronym", ""), settings=m.get("settings", {})) for m in mods],
        statistics=stats,
        maximum_statistics=max_stats,
        ended_at=_normalize_to_utc(score.ended_at or score.created_at),
        has_replay=score.has_replay,
        rank_global=rank_global,
        position=rank_global,
        user=user_compact,
        beatmap=beatmap_compact,
        beatmapset=beatmapset_compact,
    )


@router.put("/scores/{score_id}/pin", status_code=204)
@router.delete("/scores/{score_id}/pin", status_code=204)
async def set_score_pin(score_id: int, request: Request, db: DbSession, user: ActiveUser) -> Response:
    score = await db.scalar(select(Score).where(
        Score.id == score_id, Score.user_id == user.id,
    ).with_for_update())
    if score is None:
        raise OsuError(code=404, error="Score not found", message="Score not found")
    if request.method == "DELETE":
        score.pinned_at = None
    elif score.pinned_at is None:
        score.pinned_at = datetime.now(UTC)
    return Response(status_code=204)


@router.get("/scores/{score_id}", response_model=ScoreResponse)
async def get_score(db: DbSession, score_id: int) -> ScoreResponse:
    """Get a score by ID."""
    result = await db.execute(
        select(Score)
        .options(selectinload(Score.user), selectinload(Score.beatmap))
        .where(Score.id == score_id),
    )
    score = result.scalar_one_or_none()

    if not score:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Score not found",
            message="Score not found",
        )

    # Calculate rank on leaderboard
    rank_global = None
    if score.passed and score.ranked:
        rank_result = await db.execute(
            select(func.count(Score.id) + 1)
            .join(User, User.id == Score.user_id)
            .where(
                User.is_restricted.is_(False),
                and_(
                    Score.beatmap_id == score.beatmap_id,
                    Score.variant == score.variant,
                    Score.passed.is_(True),
                    Score.ranked.is_(True),
                    Score.total_score > score.total_score,
                ),
            ),
        )
        rank_global = rank_result.scalar()

    return _score_to_response(score, include_beatmap=True, rank_global=rank_global)


@router.get("/scores/{score_id}/download")
async def download_score_replay(
    db: DbSession,
    user: ActiveUser,
    score_id: int,
) -> Response:
    """Download replay file for a submitted score."""
    result = await db.execute(select(Score).where(Score.id == score_id))
    score = result.scalar_one_or_none()

    if not score or not score.has_replay:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Replay not found",
            message="Replay not found",
        )

    replay_service = ReplayStorageService()
    replay = await replay_service.get_score_replay(score.id)
    if replay is None:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Replay file missing",
            message="Replay file missing",
        )

    return Response(
        content=replay,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{score.id}.osr"'},
    )

@router.get("/beatmaps/{beatmap_id}/scores")
@router.get("/beatmaps/{beatmap_id}/solo-scores")
async def get_beatmap_scores(
    db: DbSession,
    beatmap_id: int,
    mode: str | None = Query(None),
    mods: str | None = Query(None),
    type: str = Query("global"),
    limit: int = Query(50, ge=1, le=100),
    variant: str | None = Query(None, description="vanilla, rx or ap; defaults to what mods asks for"),
    user: OptionalUser = None,
    mods_array: Annotated[list[str] | None, Query(alias="mods[]")] = None,
) -> dict:
    """Get top scores and the requesting player's best on the selected board."""
    active = await get_active_board().get(user.id) if user is not None else Variant.VANILLA
    requested_mods = " ".join([mods or "", *(mods_array or [])])
    try:
        board = board_for_request(variant, requested_mods, active)
    except ValueError:
        raise OsuError(code=400, error="Invalid variant", message="variant must be vanilla, rx or ap") from None

    service = BeatmapService(db)
    try:
        beatmap = await service.get_beatmap(beatmap_id)
    finally:
        await service.close()

    if not beatmap:
        raise OsuError(code=404, error="Beatmap not found", message="Beatmap not found")

    ruleset = beatmap.mode
    if mode is not None:
        requested_mode = next((value for value in GameMode if _mode_to_string(value) == mode.lower()), None)
        if requested_mode is None:
            raise OsuError(code=400, error="Invalid ruleset", message="Invalid ruleset")
        ruleset = requested_mode
    if not supports_variant(ruleset, board):
        board = Variant.VANILLA

    best_of_player = (
        func.row_number()
        .over(partition_by=Score.user_id, order_by=(Score.total_score.desc(), Score.id.asc()))
        .label("player_rank")
    )
    candidates = (
        select(Score.id.label("score_id"), Score.total_score, best_of_player)
        .join(User, User.id == Score.user_id)
        .where(
            User.is_restricted.is_(False),
            Score.beatmap_id == beatmap_id,
            Score.ruleset_id == int(ruleset),
            Score.variant == int(board),
            Score.passed.is_(True),
            Score.ranked.is_(True),
        )
        .subquery()
    )
    # Compute positions and total size before taking the top page and the caller's score.
    positions = (
        select(
            candidates.c.score_id,
            func.row_number().over(order_by=(candidates.c.total_score.desc(), candidates.c.score_id)).label("position"),
            func.count().over().label("score_count"),
        )
        .where(candidates.c.player_rank == 1)
        .subquery()
    )
    top = positions.c.position <= limit
    query = (
        select(Score, positions.c.position, positions.c.score_count)
        .options(selectinload(Score.user))
        .join(positions, positions.c.score_id == Score.id)
        .where(top if user is None else or_(top, Score.user_id == user.id))
        .order_by(positions.c.position)
    )
    rows = (await db.execute(query)).all()
    scores = []
    personal_best = None
    for score, position, _ in rows:
        response = _score_to_response(score, rank_global=position)
        if position <= limit:
            scores.append(response)
        if user is not None and score.user_id == user.id:
            personal_best = {"position": position, "score": response}

    return {
        "score_count": rows[0].score_count if rows else 0,
        "scores": scores,
        "user_score": personal_best,
    }


@router.put("/beatmaps/{beatmap_id}/solo/scores/{token_id}", response_model=ScoreResponse)
async def submit_score(
    db: DbSession,
    user: ActiveUser,
    background_tasks: BackgroundTasks,
    beatmap_id: int,
    token_id: int,
    score_data: ScoreSubmissionRequest,
) -> ScoreResponse:
    """Submit a score using a score token."""
    # Verify token (check score_id is None to see if unused - official doesn't use is_used flag)
    result = await db.execute(
        select(ScoreToken).where(
            and_(
                ScoreToken.id == token_id,
                ScoreToken.user_id == user.id,
                ScoreToken.beatmap_id == beatmap_id,
                ScoreToken.score_id.is_(None),  # Token is unused if score_id is null
            ),
        ),
    )
    token = result.scalar_one_or_none()

    if not token:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Score token not found or already used",
            message="Score token not found or already used",
        )

    if score_data.ruleset_id is not None and score_data.ruleset_id != token.ruleset_id:
        raise OsuError(code=422, error="Invalid ruleset", message="Score ruleset must match the token")
    if token.playlist_item_id is not None and not await scheduled_playlist_accepts_scores(db, token.playlist_item_id):
        raise OsuError(code=403, error="Scheduled playlist is closed", message="Scheduled playlist is closed")

    # Fetch beatmap (should already exist from token creation, but verify)
    service = BeatmapService(db)
    osu_file_path: str | None = None
    try:
        beatmap = await service.get_beatmap(beatmap_id)
        if beatmap is not None:
            osu_file_path = await service.ensure_osu_file(beatmap)
    finally:
        await service.close()

    if not beatmap:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="Beatmap not found",
            message="Beatmap not found",
        )

    # Determine if score should be ranked (anything with leaderboard)
    ranked = score_data.passed and beatmap.status in (
        BeatmapStatus.RANKED,
        BeatmapStatus.APPROVED,
        BeatmapStatus.LOVED,
        BeatmapStatus.QUALIFIED,
    )

    # Build data JSON (matches official ScoreData format)
    data = {
        "mods": [m.model_dump() for m in score_data.mods],
        "statistics": score_data.statistics,
        "maximum_statistics": score_data.maximum_statistics,
    }
    if score_data.total_score_without_mods:
        data["total_score_without_mods"] = score_data.total_score_without_mods

    settings = get_settings()
    # RX goes to the Relax board, AP to the Autopilot board, everything else to the vanilla board.
    board = variant_for_mods(data["mods"], token.ruleset_id)
    # Only ranked/approved beatmaps award pp; loved and qualified maps never do.
    pp_eligible = ranked and beatmap.status in PERFORMANCE_STATUSES
    calculated_pp: float | None = None
    if pp_eligible and osu_file_path:
        try:
            pp_service = PPService()
            # CPU bound: in a thread, so it does not stall the event loop (and every other request) meanwhile.
            pp_result = await asyncio.to_thread(
                pp_service.calculate_for_score,
                osu_file_path,
                {
                    "ruleset_id": token.ruleset_id,
                    "mods_bitwise": pp_mods_bitwise(data["mods"], board, settings.pp_relax_autopilot_unnerfed),
                    "mods": data["mods"],
                    "max_combo": score_data.max_combo,
                    "accuracy": score_data.accuracy,
                    "statistics": score_data.statistics,
                },
            )
            result_pp = pp_result.get("pp")
            if isinstance(result_pp, float):
                calculated_pp = result_pp
            # The star rating with the play's mods, for the skill medals (see app.services.medals).
            result_stars = pp_result.get("stars")
            if isinstance(result_stars, float) and result_stars > 0:
                data["star_rating"] = result_stars
        except Exception as exc:
            logger.warning("Server-side PP calculation failed for score token %s: %s", token_id, exc)

    final_pp = None if settings.server_mode == "production" else score_data.pp
    if calculated_pp is not None:
        if final_pp is None or (board != Variant.VANILLA and settings.pp_relax_autopilot_unnerfed):
            # The client's pp for RX / AP is osu!'s reduced value, so the server's always wins on those boards.
            final_pp = calculated_pp
        elif settings.pp_validate_client_value:
            pp_diff = abs(final_pp - calculated_pp)
            if pp_diff > settings.pp_tolerance:
                logger.warning(
                    "PP mismatch for user %s on beatmap %s: client=%.5f server=%.5f diff=%.5f",
                    user.id,
                    beatmap_id,
                    final_pp,
                    calculated_pp,
                    pp_diff,
                )
                if settings.pp_use_server_value_on_mismatch:
                    final_pp = calculated_pp

    if not pp_eligible:
        final_pp = None

    capped_pp = apply_pp_cap(final_pp, board, settings)
    if final_pp is not None and capped_pp is None:
        logger.warning(
            "Score of user %s on beatmap %s is worth %.2fpp, above the %s cap: no pp awarded",
            user.id, beatmap_id, final_pp, board.label,
        )
    final_pp = capped_pp

    # Create score
    started_at = _normalize_to_utc(score_data.started_at) or _normalize_to_utc(token.created_at)
    if started_at is None:
        started_at = datetime.now(UTC)

    ended_at = _normalize_to_utc(score_data.ended_at) or datetime.now(UTC)
    if ended_at < started_at:
        ended_at = started_at

    # Claim the token in the same transaction as the score, after map and PP I/O.
    claimed = await db.scalar(select(ScoreToken.id).where(
        ScoreToken.id == token.id, ScoreToken.score_id.is_(None),
    ).with_for_update())
    if claimed is None:
        raise OsuError(code=409, error="Score token already used", message="Score token already used")

    score = Score(
        user_id=user.id,
        beatmap_id=beatmap_id,
        ruleset_id=token.ruleset_id,
        variant=int(board),
        data=json.dumps(data),
        total_score=score_data.total_score,
        accuracy=score_data.accuracy,
        pp=final_pp,
        max_combo=score_data.max_combo,
        rank=score_data.rank,
        passed=score_data.passed,
        ranked=ranked,
        preserve=score_data.passed,  # Preserve passing scores like official
        started_at=started_at,
        ended_at=ended_at,
        build_id=token.build_id,
    )
    db.add(score)
    await db.flush()  # Get score ID
    if score.id <= 0:
        raise OsuError(
            code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error="Invalid score id generated",
            message="Invalid score id generated",
        )

    # Mark token as used by setting score_id
    token.score_id = score.id

    multiplayer_room_score_event = await _create_multiplayer_room_score_event(db, token, score)

    # Update beatmap play count
    beatmap.play_count += 1
    if score_data.passed:
        beatmap.pass_count += 1

    await db.flush()

    # Persist replay buffered from spectator frame stream for successful plays only.
    try:
        hub_state = await get_hub_state_service()
        replay_bundles = await hub_state.get_replay_frame_bundles(token.id, frames_only=True)
        is_failed_score = (not score_data.passed) or score_data.rank.strip().upper() == "F"

        if is_failed_score:
            await hub_state.clear_replay_frame_bundles(token.id)
            logger.info(
                "Skipping replay persistence for failed score %s (token %s)",
                score.id,
                token.id,
            )
        elif replay_bundles:
            replay_service = ReplayStorageService()
            replay_path = await replay_service.persist_score_replay(
                score_id=score.id,
                username=user.username,
                beatmap_checksum=beatmap.checksum,
                ruleset_id=token.ruleset_id,
                ended_at=ended_at,
                build_id=token.build_id,
                total_score=score.total_score,
                max_combo=score.max_combo,
                beatmap_max_combo=beatmap.max_combo,
                statistics=score_data.statistics,
                mods=data["mods"],
                frame_bundles=replay_bundles,
            )
            if replay_path is not None:
                score.has_replay = True
                await hub_state.clear_replay_frame_bundles(token.id)
                logger.info("Stored replay for score %s at %s", score.id, replay_path)
        else:
            logger.info("No replay frame bundles buffered for token %s", token.id)
    except Exception as exc:
        logger.warning("Replay persistence failed for score token %s: %s", token.id, exc)

    # User statistics (play count, ranked score, pp, ranks, ...) are not computed here. Once the score is
    # committed it is handed to the score statistics worker, which notifies the client when it is done.

    # TODO: Check for new personal best

    # Calculate rank on leaderboard (count scores with higher total_score)
    rank_global = None
    if score_data.passed and ranked:
        rank_result = await db.execute(
            select(func.count(Score.id) + 1).where(
                and_(
                    Score.beatmap_id == beatmap_id,
                    Score.variant == score.variant,
                    Score.passed.is_(True),
                    Score.ranked.is_(True),
                    Score.total_score > score.total_score,
                ),
            ),
        )
        rank_global = rank_result.scalar()

    # Load user for response
    result = await db.execute(select(User).where(User.id == user.id))
    score.user = result.scalar_one()

    response = _score_to_response(score, rank_global=rank_global)

    # Commit first so the worker only ever sees persisted scores.
    await db.commit()

    # A Relax / Autopilot submit puts the player on that board for 30 minutes; any submit renews the timer.
    await get_active_board().set(user.id, board)

    # The worker emits UserScoreProcessed once statistics are updated.
    get_score_worker().enqueue(score.id)

    if multiplayer_room_score_event is not None:
        background_tasks.add_task(send_multiplayer_room_score_set, multiplayer_room_score_event)

    return response


@router.get("/users/{user_id}/scores/{type}")
async def get_user_scores(
    db: DbSession,
    user_id: int,
    type: str,
    mode: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    variant: str | None = Query(None, description="vanilla, rx or ap"),
) -> list[ScoreResponse]:
    """Get a user's scores by type (best, recent, firsts).

    `best` and `firsts` come from one board (vanilla unless `variant` says otherwise); `recent` lists the plays
    of every board unless `variant` narrows it.
    """
    # Verify user exists
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise OsuError(
            code=status.HTTP_404_NOT_FOUND,
            error="User not found",
            message="User not found",
        )

    # Build query based on type
    query = (
        select(Score)
        .options(selectinload(Score.beatmap).selectinload(Beatmap.beatmapset))
        .where(Score.user_id == user_id)
    )
    mode_enum = {"osu": 0, "taiko": 1, "fruits": 2, "mania": 3}.get(mode or "")
    if mode_enum is not None:
        query = query.where(Score.ruleset_id == mode_enum)
    if variant is not None and variant != "":
        query = query.where(Score.variant == int(board_for_request(variant, None)))
    elif type in {"best", "firsts"}:
        board = await get_active_board().get(user_id)  # the same board the profile header shows
        query = query.where(Score.variant == int(board))

    if type == "best":
        query = query.where(
            and_(Score.passed.is_(True), Score.ranked.is_(True)),
        ).order_by(Score.pp.desc().nullslast())
    elif type == "pinned":
        query = query.where(Score.pinned_at.is_not(None)).order_by(Score.pinned_at.desc(), Score.id.desc())
    elif type == "recent":
        query = query.order_by(Score.ended_at.desc())
    elif type == "firsts":
        query = query.where(first_place_condition()).order_by(Score.ended_at.desc())
    else:
        raise OsuError(
            code=status.HTTP_400_BAD_REQUEST,
            error=f"Invalid score type: {type}",
            message=f"Invalid score type: {type}",
        )

    query = query.offset(offset).limit(limit)

    result = await db.execute(query)
    scores = result.scalars().all()

    # Attach user to scores for response
    for score in scores:
        score.user = user

    return [_score_to_response(s, include_beatmap=True) for s in scores]
