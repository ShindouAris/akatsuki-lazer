"""Schedule progression events and award profile badges."""

import argparse
import asyncio
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models.beatmap import Beatmap
from app.models.legacy import MatchmakingPool, RankedSeason
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerRoom, RoomType
from app.models.user import User, UserBadge
from app.services.progression import season_standings


def utc_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("Include a timezone in the date and time")
    return parsed.astimezone(UTC)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    daily = commands.add_parser("daily")
    daily.add_argument("day", type=date.fromisoformat)
    daily.add_argument("beatmap_id", type=int)
    spotlight = commands.add_parser("spotlight")
    spotlight.add_argument("room_id", type=int)
    spotlight.add_argument("start", type=utc_datetime)
    spotlight.add_argument("end", type=utc_datetime)
    season = commands.add_parser("season")
    season.add_argument("pool_id", type=int)
    season.add_argument("name")
    season.add_argument("start", type=utc_datetime)
    season.add_argument("end", type=utc_datetime)
    badge = commands.add_parser("badge")
    badge.add_argument("user_id", type=int)
    reward = commands.add_parser("season-rewards")
    reward.add_argument("season_id", type=int)
    reward.add_argument("--top", required=True, type=int)
    for command in (badge, reward):
        command.add_argument("--image", required=True)
        command.add_argument("--description", required=True)
        command.add_argument("--image-url", required=True)
        command.add_argument("--url", required=True)
    args = parser.parse_args()
    async with async_session_maker() as db:
        if args.command == "daily":
            beatmap = await db.get(Beatmap, args.beatmap_id)
            if beatmap is None:
                parser.error("Beatmap must exist in the local database")
            starts = datetime.combine(args.day, time.min, UTC)
            existing = await db.scalar(select(MultiplayerRoom.id).where(
                MultiplayerRoom.category == "daily_challenge", MultiplayerRoom.starts_at == starts,
            ))
            if existing is not None:
                print(existing)
                return
            room = MultiplayerRoom(
                name=f"Daily Challenge {args.day}", type=RoomType.PLAYLISTS, category="daily_challenge",
                starts_at=starts, ends_at=starts + timedelta(days=1),
            )
            db.add(room)
            await db.flush()
            db.add(MultiplayerPlaylistItem(room_id=room.id, beatmap_id=beatmap.id, ruleset_id=int(beatmap.mode)))
            print(room.id)
        elif args.command == "spotlight":
            room = await db.get(MultiplayerRoom, args.room_id)
            if room is None or room.type != RoomType.PLAYLISTS or room.category == "daily_challenge":
                parser.error("Select an ordinary playlist room")
            if args.start >= args.end:
                parser.error("The spotlight must end after it starts")
            if len({item.ruleset_id for item in room.playlist_items}) != 1:
                parser.error("A spotlight must have items from exactly one ruleset")
            room.category = "spotlight"
            room.starts_at = args.start
            room.ends_at = args.end
            print(room.id)
        elif args.command == "season":
            pool = await db.get(MatchmakingPool, args.pool_id)
            if pool is None or not pool.active or pool.type != "ranked_play":
                parser.error("Select an active ranked pool")
            if args.start >= args.end:
                parser.error("The season must end after it starts")
            existing = await db.scalar(select(RankedSeason).where(
                RankedSeason.starts_at < args.end, RankedSeason.ends_at > args.start,
            ))
            if existing is not None:
                original_start = existing.starts_at.replace(tzinfo=existing.starts_at.tzinfo or UTC)
                original_end = existing.ends_at.replace(tzinfo=existing.ends_at.tzinfo or UTC)
                if (existing.name, existing.pool_id, original_start, original_end) == (
                    args.name, args.pool_id, args.start, args.end,
                ):
                    print(existing.id)
                    return
                parser.error("The client displays one active season at a time")
            row = RankedSeason(name=args.name, pool_id=pool.id, starts_at=args.start, ends_at=args.end)
            db.add(row)
            await db.flush()
            print(row.id)
        else:
            if args.command == "badge":
                if await db.get(User, args.user_id) is None:
                    parser.error("User does not exist")
                recipients = [args.user_id]
            else:
                row = await db.get(RankedSeason, args.season_id)
                if row is None or row.ends_at.replace(tzinfo=row.ends_at.tzinfo or UTC) > datetime.now(UTC):
                    parser.error("Select a season that has ended")
                if args.top < 1:
                    parser.error("--top must be at least 1")
                standings = season_standings(row).subquery()
                recipients = (await db.scalars(select(standings.c.user_id).where(standings.c.rank <= args.top))).all()
            granted = 0
            for user_id in recipients:
                if await db.get(UserBadge, (user_id, args.image)) is None:
                    db.add(UserBadge(
                        user_id=user_id, image=args.image, description=args.description, image_url=args.image_url,
                        url=args.url,
                    ))
                    granted += 1
            print(f"Awarded {granted} badges")
        await db.commit()


if __name__ == "__main__":
    asyncio.run(main())
