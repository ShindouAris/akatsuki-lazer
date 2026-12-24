"""Expose curated playlist rooms through the lazer spotlights API."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from app.api.deps import DbSession, OptionalUser
from app.api.v2.beatmaps import _beatmapset_to_compact
from app.api.v2.rooms import room_leaderboard
from app.models.beatmap import Beatmap, BeatmapSet
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerRoom, MultiplayerScore, RoomType

router = APIRouter()
SPOTLIGHT_CATEGORY = "spotlight"
RULESETS = {"osu": 0, "taiko": 1, "fruits": 2, "mania": 3}


def _spotlight_rooms():
    return select(MultiplayerRoom).where(
        MultiplayerRoom.category == SPOTLIGHT_CATEGORY, MultiplayerRoom.type == RoomType.PLAYLISTS,
        MultiplayerRoom.starts_at <= datetime.now(UTC), MultiplayerRoom.ends_at.is_not(None),
    )


def _metadata(room: MultiplayerRoom, participants: int | None = None) -> dict:
    return {
        "id": room.id, "name": room.name, "type": "special", "mode_specific": True,
        "start_date": room.starts_at, "end_date": room.ends_at, "participant_count": participants,
    }


@router.get("/spotlights")
async def spotlights(db: DbSession) -> dict:
    rooms = (await db.scalars(_spotlight_rooms().order_by(MultiplayerRoom.starts_at.desc(), MultiplayerRoom.id.desc()))).all()
    return {"spotlights": [_metadata(room) for room in rooms]}


@router.get("/rankings/{ruleset}/charts")
async def spotlight_rankings(
    db: DbSession, user: OptionalUser, ruleset: str, spotlight: int,
    filter: Literal["all", "friends"] = Query("all"),
) -> dict:
    mode = RULESETS.get(ruleset)
    if mode is None:
        raise HTTPException(404, "Ruleset not found")
    room = await db.scalar(_spotlight_rooms().where(MultiplayerRoom.id == spotlight))
    if room is None:
        raise HTTPException(404, "Spotlight not found")
    sets = (await db.scalars(
        select(BeatmapSet).join(Beatmap, Beatmap.beatmapset_id == BeatmapSet.id)
        .join(MultiplayerPlaylistItem, MultiplayerPlaylistItem.beatmap_id == Beatmap.id)
        .where(MultiplayerPlaylistItem.room_id == room.id, MultiplayerPlaylistItem.ruleset_id == mode)
        .distinct().order_by(BeatmapSet.id)
    )).all()
    count = await db.scalar(select(func.count(func.distinct(MultiplayerScore.user_id))).where(
        MultiplayerScore.room_id == room.id, MultiplayerScore.created_at >= room.starts_at,
        MultiplayerScore.created_at < room.ends_at,
    )) if sets else 0
    board = (await room_leaderboard(db, user, room.id, limit=50, friends_only=filter == "friends"))["leaderboard"] if sets else []
    ranking = [{
        "user": entry["user"], "global_rank": entry["position"], "ranked_score": entry["total_score"],
        "total_score": entry["total_score"], "play_count": entry["attempts"],
        "hit_accuracy": entry["accuracy"] * 100, "pp": entry["pp"] or 0,
    } for entry in board]
    return {
        "spotlight": _metadata(room, count), "beatmapsets": [_beatmapset_to_compact(item) for item in sets],
        "ranking": ranking, "total": count, "cursor_string": None,
    }
