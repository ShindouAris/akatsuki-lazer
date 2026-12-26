"""Recalculate ranked scores from stored .osu files. Run during a maintenance window."""

import argparse
import asyncio
import json
import math
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.models.beatmap import Beatmap
from app.models.score import Score
from app.models.user import GameMode, User, UserStatistics
from app.services.leaderboard import Leaderboard
from app.services.pp import PPService, apply_pp_cap, pp_mods_bitwise
from app.services.score_stats import (
    PERFORMANCE_STATUSES,
    _get_statistics_for_update,
    recompute_derived_statistics,
)
from app.services.storage import get_storage, osu_key
from app.services.variant import Variant


async def recalculate(db, mode, board, apply=False, batch_size=250):
    settings = get_settings()
    engine = PPService()
    changed = skipped = scanned = last = 0
    affected = set()
    while True:
        rows = (await db.scalars(
            select(Score).join(Beatmap, Beatmap.id == Score.beatmap_id).where(
                Score.id > last, Score.ruleset_id == int(mode), Score.variant == int(board),
                Score.passed.is_(True), Score.ranked.is_(True), Beatmap.status.in_(PERFORMANCE_STATUSES),
            ).order_by(Score.id).limit(batch_size)
        )).all()
        if not rows:
            break
        for score in rows:
            scanned += 1
            last = score.id
            path = Path(settings.beatmaps_path) / "osu" / f"{score.beatmap_id}.osu"
            if not path.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                if not await get_storage().download_to(osu_key(score.beatmap_id), path):
                    skipped += 1
                    continue
            try:
                data = json.loads(score.data)
                mods = data["mods"]
                result = await asyncio.to_thread(engine.calculate_for_score, str(path), {
                    "ruleset_id": int(mode), "mods": mods, "max_combo": score.max_combo,
                    "accuracy": score.accuracy, "statistics": data["statistics"],
                    "mods_bitwise": pp_mods_bitwise(mods, board, settings.pp_relax_autopilot_unnerfed),
                })
                pp = result["pp"]
                if pp is None or not math.isfinite(pp) or pp < 0:
                    raise ValueError("invalid pp")
            except (ValueError, KeyError, TypeError, RuntimeError, AttributeError) as error:
                print(f"Skipping score {last}: {error}")
                skipped += 1
                continue
            value = apply_pp_cap(pp, board, settings)
            if score.pp != value:
                changed += 1
                affected.add(score.user_id)
                if apply:
                    score.pp = value
        await db.flush()

    if apply and affected:
        for uid in sorted(affected):
            stats = await _get_statistics_for_update(db, uid, mode, board)
            await recompute_derived_statistics(db, stats, await db.get(User, uid))
        await db.flush()
        # Players whose pp did not change can still move in rank.
        rows = await db.execute(
            select(
                UserStatistics,
                func.rank().over(order_by=UserStatistics.pp.desc()),
                func.rank().over(partition_by=User.country_acronym, order_by=UserStatistics.pp.desc()),
            )
            .join(User, User.id == UserStatistics.user_id)
            .where(
                UserStatistics.mode == mode, UserStatistics.variant == int(board),
                User.is_restricted.is_(False), User.is_bot.is_(False),
            ),
        )
        for stats, global_rank, country_rank in rows:
            stats.global_rank = global_rank
            stats.country_rank = country_rank
    return scanned, changed, skipped


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Commit each board and rebuild its Redis index")
    parser.add_argument("--mode", choices=[m.name.lower() for m in GameMode])
    parser.add_argument("--board", choices=[v.name.lower() for v in Variant])
    args = parser.parse_args()
    print("APPLY" if args.apply else "DRY RUN")
    async with Redis.from_url(get_settings().redis_url) as redis:
        if args.apply:
            await redis.ping()
        for mode in GameMode:
            if args.mode and mode.name.lower() != args.mode:
                continue
            for board in Variant:
                if args.board and board.name.lower() != args.board:
                    continue
                async with async_session_maker() as db:
                    counts = await recalculate(db, mode, board, args.apply)
                    print(mode.name, board.name, "scanned/changed/skipped", counts)
                    if args.apply and counts[0]:
                        await db.commit()
                        await Leaderboard(redis).rebuild(db, mode, board)


if __name__ == "__main__":
    asyncio.run(main())
