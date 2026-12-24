"""Read-only ranked play data for lazer profiles."""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.legacy import MatchmakingPool
from app.models.legacy import MatchmakingUserEloHistory as History
from app.models.legacy import MatchmakingUserStats as Stats
from app.services.rating import contests_in, parse_elo_data


async def matchmaking_stats(db: AsyncSession, user_id: int) -> list[dict]:
    rows = (await db.execute(
        select(Stats, MatchmakingPool)
        .join(MatchmakingPool, Stats.pool_id == MatchmakingPool.id)
        .where(Stats.user_id == user_id, MatchmakingPool.active.is_(True), MatchmakingPool.type == "ranked_play")
        .order_by(Stats.pool_id)
    )).all()
    if not rows:
        return []

    ratings = {pool.id: round(parse_elo_data(stats.elo_data).mu) for stats, pool in rows}
    # Match the hub's ranking rules, including ties and players without a completed match.
    ranks = dict.fromkeys(ratings, 1)
    for pool_id, data in await db.execute(
        select(Stats.pool_id, Stats.elo_data).where(Stats.pool_id.in_(ratings.keys()))
    ):
        if contests_in(data) and round(parse_elo_data(data).mu) > ratings[pool_id]:
            ranks[pool_id] += 1

    position = func.row_number().over(partition_by=History.pool_id, order_by=History.id.desc())
    recent = select(
        History.pool_id, History.id, History.room_id, History.result, History.elo_after, History.created_at,
        position.label("position"),
    ).where(History.user_id == user_id, History.pool_id.in_(ratings.keys())).subquery()
    history = defaultdict(list)
    for entry in (await db.execute(
        select(recent).where(recent.c.position <= 10).order_by(recent.c.id.desc())
    )).mappings():
        history[entry["pool_id"]].append({
            key: entry[key] for key in ("id", "room_id", "result", "elo_after", "created_at")
        })

    return [
        {
            "user_id": user_id, "pool_id": pool.id, "rating": ratings[pool.id],
            "plays": plays, "rank": ranks[pool.id] if plays else None,
            "is_rating_provisional": not plays, "total_points": stats.total_points,
            "first_placements": stats.first_placements, "recent_history": history[pool.id],
            "pool": {
                "id": pool.id, "name": pool.name, "active": pool.active,
                "ruleset_id": pool.ruleset_id, "variant_id": pool.variant_id,
            },
        }
        for stats, pool in rows
        for plays in [contests_in(stats.elo_data)]
    ]
