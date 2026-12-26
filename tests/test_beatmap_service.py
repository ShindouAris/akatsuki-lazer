"""Beatmap service tests."""

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.beatmap import BeatmapSet
from app.models.user import User
from app.services.beatmaps import BeatmapService


@pytest.mark.asyncio
async def test_cache_beatmapset_ignores_missing_owner_user(db_session: AsyncSession) -> None:
    """Unknown owner IDs should be stored as NULL to avoid FK violations."""
    service = BeatmapService(db_session)

    beatmapset = await service._cache_beatmapset({
        "id": 123456,
        "offset": -23,
        "user_id": 19425672,
        "artist": "artist",
        "title": "title",
        "creator": "creator",
        "status": "pending",
        "beatmaps": [],
    })

    assert beatmapset.user_id is None

    result = await db_session.execute(select(BeatmapSet).where(BeatmapSet.id == 123456))
    persisted = result.scalar_one()
    assert persisted.user_id is None
    assert persisted.offset == -23


@pytest.mark.asyncio
async def test_cache_beatmapset_keeps_existing_owner_user(db_session: AsyncSession) -> None:
    """Existing owner IDs should still be persisted normally."""
    owner = User(
        username="beatmap_owner",
        email="beatmap_owner@example.com",
        password_hash="hash",
        country_acronym="US",
    )
    db_session.add(owner)
    await db_session.flush()

    service = BeatmapService(db_session)
    beatmapset = await service._cache_beatmapset({
        "id": 123457,
        "user_id": owner.id,
        "artist": "artist",
        "title": "title",
        "creator": "creator",
        "status": "pending",
        "beatmaps": [],
    })

    assert beatmapset.user_id == owner.id

    result = await db_session.execute(select(BeatmapSet).where(BeatmapSet.id == 123457))
    persisted = result.scalar_one()
    assert persisted.user_id == owner.id


@pytest.mark.asyncio
async def test_has_leaderboard_search_leaves_out_qualified_maps(db_session: AsyncSession) -> None:
    """The default "Has Leaderboard" search lists ranked, approved and loved maps only."""
    from app.services.beatmaps import BeatmapsetSearchResult

    service = BeatmapService(db_session)
    sets = [{"id": i, "status": s} for i, s in enumerate(["ranked", "qualified", "loved", "approved", "pending"])]

    async def fake_source(*args, **kwargs) -> BeatmapsetSearchResult:
        return BeatmapsetSearchResult(beatmapsets=list(sets), cursor_string="next", total=5)

    service._search_beatmapsets_source = fake_source  # type: ignore[method-assign]

    leaderboard = await service.search_beatmapsets(status="leaderboard")
    qualified = await service.search_beatmapsets(status="qualified")

    assert [s["status"] for s in leaderboard.beatmapsets] == ["ranked", "loved", "approved"]
    assert leaderboard.cursor_string == "next"  # paging is the source's, untouched
    assert len(qualified.beatmapsets) == 5  # other categories are not trimmed


@pytest.mark.asyncio
async def test_mirror_search_skips_missing_set_id_without_losing_next_page(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = BeatmapService(db_session)
    monkeypatch.setattr(service, "_settings", service._settings.model_copy(update={"use_beatmap_mirror": True}))
    rows = [{"Artist": "Missing ID"}, *({"SetID": i} for i in range(1, 50))]

    async with httpx.AsyncClient(
        base_url="https://mirror.example",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=rows)),
    ) as mirror:
        async def get_client():
            return mirror

        monkeypatch.setattr(service, "_get_http_client", get_client)
        result = await service.search_beatmapsets(status="any")

    assert [item["id"] for item in result.beatmapsets] == list(range(1, 50))
    assert result.cursor_string == "50"
