from datetime import UTC, datetime, timedelta

import pytest

from app.core.security import create_token_pair
from app.models.beatmap import BeatmapStatus
from app.models.community import NewsPost
from app.models.multiplayer import MultiplayerPlaylistItem, MultiplayerRoom, MultiplayerScore, RoomType
from tests.test_score_stats import make_beatmap, make_user


def auth(user):
    return {"Authorization": f"Bearer {create_token_pair(user.id, ['*']).access_token}"}


@pytest.mark.asyncio
async def test_comment_threads_use_lazer_form_and_preserve_replies_on_delete(client, db_session):
    user = await make_user(db_session, "commenter")
    other = await make_user(db_session, "voter")
    beatmap = await make_beatmap(db_session, BeatmapStatus.RANKED)
    now = datetime.now(UTC)
    article = NewsPost(slug="hello", title="Hello", author="Staff", body="<script>unsafe</script>",
                       published_at=now - timedelta(days=1))
    future = NewsPost(slug="future", title="Later", author="Staff", body="draft", published_at=now + timedelta(days=1))
    db_session.add_all([article, future])
    await db_session.commit()

    url = "/api/v2/comments"

    def form(message, parent=0):
        return {
            "comment[commentable_type]": "beatmapset", "comment[commentable_id]": beatmap.beatmapset_id,
            "comment[message]": message, "comment[parent_id]": parent,
        }

    created = await client.post(url, headers=auth(user), data=form("<b>hello</b>"))
    assert created.status_code == 200, created.text
    comment = created.json()["comments"][0]
    assert comment["message_html"] == "&lt;b&gt;hello&lt;/b&gt;"
    cid = comment["id"]
    reply = await client.post(url, headers=auth(other), data=form("reply", cid))
    assert reply.status_code == 200 and reply.json()["comments"][0]["parent_id"] == cid
    assert (await client.post(url, headers=auth(other), data={
        **form("bad reply", cid), "comment[commentable_type]": "newspost", "comment[commentable_id]": article.id,
    })).status_code == 422

    vote = f"{url}/{cid}/vote"
    for _ in range(2):
        result = await client.post(vote, headers=auth(other))
        assert result.json()["user_votes"] == [cid] and result.json()["comments"][0]["votes_count"] == 1
    assert (await client.delete(vote, headers=auth(other))).json()["user_votes"] == []
    assert (await client.delete(f"{url}/{cid}", headers=auth(other))).status_code == 403
    assert (await client.delete(f"{url}/{cid}", headers=auth(user))).json()["comments"][0]["message"] == ""

    params = {"commentable_type": "beatmapset", "commentable_id": beatmap.beatmapset_id, "parent_id": 0}
    thread = (await client.get(url, params=params)).json()
    assert thread["top_level_count"] == 1 and thread["comments"][0]["replies_count"] == 1
    assert thread["comments"][0]["deleted_at"]
    assert len((await client.get(url, params={**params, "parent_id": cid})).json()["comments"]) == 1
    feed = (await client.get("/api/v2/news")).json()
    assert [post["slug"] for post in feed["news_posts"]] == ["hello"]
    article_page = await client.get("/home/news/hello")
    assert "&lt;script&gt;unsafe&lt;/script&gt;" in article_page.text
    assert (await client.get("/home/news/future")).status_code == 404
    discussion = await client.post(url, headers=auth(user), data={
        **form("00:12 - timing feedback"), "comment[commentable_type]": "beatmap_discussion",
        "comment[commentable_id]": beatmap.id,
    })
    assert discussion.status_code == 200, discussion.text
    page = await client.get(f"/beatmapsets/{beatmap.beatmapset_id}/discussion/{beatmap.id}")
    assert "timing feedback" in page.text and "reply" not in page.text
    assert (await client.get(f"/beatmapsets/{beatmap.beatmapset_id + 1}/discussion/{beatmap.id}")).status_code == 404


@pytest.mark.asyncio
async def test_team_join_and_playlist_score_aggregation(client, db_session):
    owner = await make_user(db_session, "teamowner")
    guest = await make_user(db_session, "teamguest")
    beatmap = await make_beatmap(db_session, BeatmapStatus.RANKED)
    start = datetime.now(UTC) - timedelta(days=1)
    room = MultiplayerRoom(name="Playlist spotlight", type=RoomType.PLAYLISTS, host_id=owner.id,
                           starts_at=start, ends_at=start + timedelta(days=2), category="spotlight")
    db_session.add(room)
    await db_session.flush()
    item = MultiplayerPlaylistItem(room_id=room.id, beatmap_id=beatmap.id)
    db_session.add(item)
    await db_session.flush()
    for user, total, passed in ((owner, 4000, False), (owner, 1200, True), (owner, 1000, True), (guest, 900, True)):
        db_session.add(MultiplayerScore(room_id=room.id, playlist_item_id=item.id, user_id=user.id,
                                        passed=passed, total_score=total, accuracy=98))
    await db_session.commit()

    created = await client.post("/api/v2/teams", headers=auth(owner), json={"name": "Example", "short_name": "EX"})
    assert created.status_code == 201, created.text
    team = created.json()["id"]
    join = f"/api/v2/teams/{team}/membership"
    for _ in range(2):
        assert (await client.put(join, headers=auth(guest))).status_code == 204
    assert (await client.get("/api/v2/teams/@EX/osu")).json()["empty_slots"] == 48
    assert (await client.get(f"/api/v2/users/{guest.id}")).json()["team"]["id"] == team
    assert (await client.delete(join, headers=auth(owner))).status_code == 204
    assert (await client.get(f"/api/v2/teams/{team}/")).json()["leader"]["id"] == guest.id

    base = f"/api/v2/rooms/{room.id}"
    entry = f"{base}/users/{guest.id}"
    for _ in range(2):
        assert (await client.put(entry, headers=auth(guest))).json()["participant_count"] == 1
    for _ in range(2):
        assert (await client.delete(entry, headers=auth(guest))).status_code == 204
    assert (await client.get(base)).json()["participant_count"] == 0
    response = await client.get(f"{base}/leaderboard", params={"limit": 1}, headers=auth(guest))
    assert response.status_code == 200, response.text
    top, = response.json()["leaderboard"]
    assert (top["attempts"], top["completed"], top["total_score"], top["accuracy"]) == (3, 1, 1200, 0.98)
    assert response.json()["user_score"]["position"] == 2
    charts = "/api/v2/rankings/osu/charts"
    assert (await client.get(charts, params={"spotlight": room.id})).json()["ranking"][0]["ranked_score"] == 1200
    friend_chart = await client.get(charts, params={"spotlight": room.id, "filter": "friends"}, headers=auth(guest))
    assert [row["user"]["id"] for row in friend_chart.json()["ranking"]] == [guest.id]
    assert (await client.delete(base, headers=auth(guest))).status_code == 403
    assert (await client.delete(base, headers=auth(owner))).status_code == 204
