from datetime import UTC, datetime, timedelta

import pytest

from app.core.security import create_token_pair
from app.models.beatmap import BeatmapStatus
from app.models.legacy import MatchmakingPool, MatchmakingUserEloHistory, RankedSeason
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerRoom, MultiplayerScore, RoomType
from app.models.user import UserBadge
from tests.test_score_stats import make_beatmap, make_score, make_user
from tests.test_score_stats import session_maker as session_maker


@pytest.mark.asyncio
async def test_progression_profile_and_pin_permissions(client, db_session):
    user = await make_user(db_session, "progression")
    other = await make_user(db_session, "otherprogression")
    beatmap = await make_beatmap(db_session, BeatmapStatus.RANKED)
    score = await make_score(db_session, user, beatmap, 900000, 100)
    pool = MatchmakingPool(name="HD", ruleset_id=0, variant_id=0, type="ranked_play", active=True)
    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    room = MultiplayerRoom(
        name="Yesterday", category="daily_challenge", type=RoomType.PLAYLISTS,
        starts_at=start - timedelta(days=1), ends_at=start,
    )
    db_session.add_all([pool, room])
    await db_session.flush()
    item = MultiplayerPlaylistItem(room_id=room.id, beatmap_id=beatmap.id)
    db_session.add(item)
    await db_session.flush()
    db_session.add_all([
        RankedSeason(name="First Season", pool_id=pool.id, starts_at=now - timedelta(days=1),
                     ends_at=now + timedelta(days=1)),
        MatchmakingUserEloHistory(
            room_id=123, pool_id=pool.id, user_id=user.id, opponent_id=other.id, result="win",
            elo_before=1500, elo_after=1510, created_at=now,
        ),
        MultiplayerScore(room_id=room.id, playlist_item_id=item.id, user_id=user.id, total_score=900000,
                         passed=True, created_at=start - timedelta(minutes=30)),
        UserBadge(user_id=user.id, image="winner", description="Winner", image_url="https://example.com/winner.png",
                  url="https://example.com/season"),
    ])
    await db_session.commit()

    def headers(player):
        return {"Authorization": f"Bearer {create_token_pair(player.id, ['*']).access_token}"}

    day_url = f"/api/v2/rooms/{room.id}/playlist/{item.id}/scores"
    assert (await client.post(day_url, headers=headers(user), data={
        "beatmap_id": beatmap.id, "beatmap_hash": beatmap.checksum, "ruleset_id": 0,
    })).status_code == 403
    assert (await client.post("/api/v2/rooms", headers=headers(user), json={
        "name": "fake challenge", "category": "daily_challenge",
    })).status_code == 403
    rating = await client.get(f"/api/v2/users/{user.id}/matchmaking/{pool.id}/history")
    assert rating.json()["history"][0]["elo_after"] == 1510
    url = f"/api/v2/scores/{score.id}/pin"
    assert (await client.put(url, headers=headers(other))).status_code == 404
    assert (await client.put(url, headers=headers(user))).status_code == 204
    assert (await client.put("/api/v2/me/pinned-badge", headers=headers(other), json={"image": "winner"})).status_code == 404
    assert (await client.put("/api/v2/me/pinned-badge", headers=headers(user), json={"image": "winner"})).status_code == 204
    profile = (await client.get(f"/api/v2/users/{user.id}")).json()
    assert profile["scores_pinned_count"] == 1
    assert profile["profile_pinned_badge"] == "winner"
    assert profile["badges"][0]["image"] == "winner"
    assert profile["current_season_stats"]["rank"] == 1
    assert profile["current_season_stats"]["total_score"] == 3
    assert profile["daily_challenge_user_stats"]["daily_streak_current"] == 1
    assert profile["daily_challenge_user_stats"]["top_10p_placements"] == 1
    pinned = f"/api/v2/users/{user.id}/scores/pinned"
    assert [entry["id"] for entry in (await client.get(pinned)).json()] == [score.id]
    assert (await client.delete(url, headers=headers(user))).status_code == 204
    assert (await client.get(pinned)).json() == []


@pytest.mark.asyncio
async def test_schedule_and_reward_commands(session_maker, monkeypatch):
    from sqlalchemy import func, select

    from app import manage_progression

    monkeypatch.setattr(manage_progression, "async_session_maker", session_maker)
    now = datetime.now(UTC)
    async with session_maker() as db:
        beatmap = await make_beatmap(db, BeatmapStatus.RANKED)
        winner = await make_user(db, "rewardwinner")
        opponent = await make_user(db, "rewardopponent")
        pool = MatchmakingPool(name="HD", ruleset_id=0, variant_id=0, type="ranked_play", active=True)
        db.add(pool)
        await db.flush()
        db.add(MatchmakingUserEloHistory(
            room_id=17, pool_id=pool.id, user_id=winner.id, opponent_id=opponent.id, result="win",
            elo_before=1500, elo_after=1510, created_at=now - timedelta(days=1),
        ))
        await db.commit()

    async def run(*args):
        monkeypatch.setattr("sys.argv", ["manage_progression", *args])
        await manage_progression.main()

    for _ in range(2):
        await run("daily", now.date().isoformat(), str(beatmap.id))
        await run("season", str(pool.id), "Season", (now - timedelta(days=3)).isoformat(), now.isoformat())
    async with session_maker() as db:
        season = (await db.scalars(select(RankedSeason))).one()
        assert await db.scalar(select(func.count()).select_from(MultiplayerRoom)) == 1
        assert await db.scalar(select(func.count()).select_from(MultiplayerPlaylistItem)) == 1
    for _ in range(2):
        await run("season-rewards", str(season.id), "--top", "1", "--image", "season1",
                  "--description", "Season 1", "--image-url", "https://example.com/badge.png",
                  "--url", "https://example.com")
    async with session_maker() as db:
        assert (await db.scalars(select(UserBadge))).one().user_id == winner.id
