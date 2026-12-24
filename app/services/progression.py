"""Build progression data from scores and completed ranked matches."""

from datetime import UTC, date, datetime, timedelta
from math import ceil

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.legacy import MatchmakingPool, MatchmakingUserEloHistory, RankedSeason
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerRoom, MultiplayerScore, RoomStatus
from app.models.score import Score
from app.models.user import User, UserBadge


async def scheduled_playlist_accepts_scores(db: AsyncSession, item_id: int) -> bool:
    room = await db.scalar(
        select(MultiplayerRoom).join(MultiplayerPlaylistItem, MultiplayerPlaylistItem.room_id == MultiplayerRoom.id)
        .where(MultiplayerPlaylistItem.id == item_id, MultiplayerRoom.category.in_(("daily_challenge", "spotlight")))
    )
    if room is None:
        return True
    if room.status == RoomStatus.CLOSED or room.starts_at is None or room.ends_at is None:
        return False
    now = datetime.now(UTC)
    starts = room.starts_at.replace(tzinfo=room.starts_at.tzinfo or UTC)
    ends = room.ends_at.replace(tzinfo=room.ends_at.tzinfo or UTC)
    return starts <= now < ends


def streaks(days: set[date], today: date, step: int) -> tuple[int, int]:
    best = length = 0
    previous = None
    interval = timedelta(days=step)
    for day in sorted(days):
        length = length + 1 if previous is not None and day - previous == interval else 1
        best = max(best, length)
        previous = day
    return best, length if previous in (today, today - interval) else 0


async def daily_challenge_stats(db: AsyncSession, user_id: int, now: datetime) -> dict:
    eligible = (
        MultiplayerRoom.category == "daily_challenge",
        MultiplayerRoom.starts_at.is_not(None),
        MultiplayerScore.created_at >= MultiplayerRoom.starts_at,
        MultiplayerScore.created_at < MultiplayerRoom.ends_at,
        MultiplayerScore.passed.is_(True),
    )
    rooms = select(MultiplayerScore.room_id).where(
        MultiplayerScore.user_id == user_id, MultiplayerScore.passed.is_(True),
    )
    best = (
        select(MultiplayerScore.room_id, MultiplayerScore.user_id, func.max(MultiplayerScore.total_score).label("score"))
        .join(MultiplayerRoom, MultiplayerRoom.id == MultiplayerScore.room_id)
        .where(*eligible, MultiplayerScore.room_id.in_(rooms))
        .group_by(MultiplayerScore.room_id, MultiplayerScore.user_id)
    ).subquery()
    placement = select(
        best.c.room_id, best.c.user_id,
        func.rank().over(partition_by=best.c.room_id, order_by=best.c.score.desc()).label("rank"),
        func.count().over(partition_by=best.c.room_id).label("players"),
    ).subquery()
    rows = (await db.execute(
        select(MultiplayerRoom.starts_at, placement.c.rank, placement.c.players, (MultiplayerRoom.ends_at <= now))
        .join(placement, placement.c.room_id == MultiplayerRoom.id)
        .where(placement.c.user_id == user_id)
    )).all()
    dates = {start.astimezone(UTC).date() if start.tzinfo else start.date() for start, *_ in rows}
    today = now.date()
    weeks = {day - timedelta(days=day.weekday()) for day in dates}
    day_best, day_current = streaks(dates, today, 1)
    week_best, week_current = streaks(weeks, today - timedelta(days=today.weekday()), 7)
    return {
        "user_id": user_id, "playcount": len(dates),
        "daily_streak_best": day_best, "daily_streak_current": day_current,
        "weekly_streak_best": week_best, "weekly_streak_current": week_current,
        "last_update": max(dates).isoformat() + "T00:00:00Z" if dates else None,
        "last_weekly_streak": max(weeks).isoformat() + "T00:00:00Z" if weeks else None,
        "top_10p_placements": sum(rank <= ceil(n / 10) for _, rank, n, finished in rows if finished),
        "top_50p_placements": sum(rank <= ceil(n / 2) for _, rank, n, finished in rows if finished),
    }


def season_standings(season: RankedSeason):
    history = MatchmakingUserEloHistory
    points = func.sum(case((history.result == "win", 3), (history.result == "draw", 1), else_=0))
    return select(
        history.user_id, points.label("points"), func.rank().over(order_by=points.desc()).label("rank"),
    ).where(
        history.pool_id == season.pool_id,
        history.created_at >= season.starts_at,
        history.created_at < season.ends_at,
    ).group_by(history.user_id)


async def season_stats(db: AsyncSession, user_id: int, now: datetime) -> dict | None:
    current = (await db.execute(
        select(RankedSeason, MatchmakingPool).join(MatchmakingPool, MatchmakingPool.id == RankedSeason.pool_id)
        .where(RankedSeason.starts_at <= now, RankedSeason.ends_at > now)
        .order_by(RankedSeason.starts_at.desc(), RankedSeason.id.desc()).limit(1)
    )).first()
    if current is None:
        return None
    season, pool = current
    history = MatchmakingUserEloHistory
    period = (history.pool_id == pool.id, history.created_at >= season.starts_at, history.created_at < season.ends_at)
    standings = season_standings(season).subquery()
    entry = (await db.execute(select(standings).where(standings.c.user_id == user_id))).first()
    if entry is None:
        return None
    games = await db.scalar(select(func.count(func.distinct(history.room_id))).where(*period))
    return {
        "rank": entry.rank, "total_score": entry.points,
        "division": {"id": 1, "name": "Ranked", "colour_tier": "Bronze", "threshold": 1.0},
        "season": {
            "id": season.id, "name": season.name, "ruleset_id": pool.ruleset_id, "variant_id": pool.variant_id,
            "start_date": season.starts_at, "end_date": season.ends_at, "room_count": games,
        },
    }


async def profile_progression(db: AsyncSession, user: User, mode: int) -> dict:
    badges = (await db.scalars(
        select(UserBadge).where(UserBadge.user_id == user.id).order_by(UserBadge.awarded_at.desc(), UserBadge.image)
    )).all()
    pinned_scores = await db.scalar(select(func.count()).select_from(Score).where(
        Score.user_id == user.id, Score.ruleset_id == int(mode), Score.pinned_at.is_not(None),
    ))
    from app.api.v2.teams import user_team

    now = datetime.now(UTC)
    return {
        "team": await user_team(db, user.id),
        "scores_pinned_count": pinned_scores,
        "badges": [{
            "awarded_at": badge.awarded_at, "description": badge.description, "image": badge.image,
            "image_url": badge.image_url, "image@2x_url": badge.image_url_2x or badge.image_url, "url": badge.url,
        } for badge in badges],
        "profile_pinned_badge": user.pinned_badge if any(b.image == user.pinned_badge for b in badges) else None,
        "daily_challenge_user_stats": await daily_challenge_stats(db, user.id, now),
        "current_season_stats": await season_stats(db, user.id, now),
    }
