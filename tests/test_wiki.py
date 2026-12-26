"""Connection guide responses for the game client and browser."""

import pytest
from httpx import AsyncClient

from app.api.v2 import wiki
from app.core.config import get_settings


@pytest.mark.asyncio
async def test_wiki_serves_the_localised_connection_guide(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(update={
        "api_base_url": "https://lazer.example.com/",
        "oauth_client_id": "17",
        "oauth_client_secret": "must-not-be-rendered",
    })
    monkeypatch.setattr(wiki, "get_settings", lambda: settings)

    for locale, language, title in (
        ("en", "en", "Connect to the server"),
        ("vi", "vi", "Kết nối máy chủ"),
        ("vi-VN", "vi", "Kết nối máy chủ"),
        ("ja", "en", "Connect to the server"),
    ):
        response = await client.get(f"/api/v2/wiki/{locale}/Main_page")
        assert response.status_code == 200
        page = response.json()
        assert page["layout"] == "article"
        assert page["path"] == "Main_page"
        assert page["locale"] == language
        assert page["title"] == title
        assert page["subtitle"] is None
        assert "connection" in page["tags"]
        assert f"# {title}" in page["markdown"]
        assert "`https://lazer.example.com`" in page["markdown"]
        assert "`17`" in page["markdown"]
        assert settings.oauth_client_secret not in response.text

    for path, language in (("/wiki", "vi"), ("/wiki/Main_page", "vi"), ("/wiki/en/Main_page", "en")):
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert f'<html lang="{language}">' in response.text
        assert "<code>https://lazer.example.com</code>" in response.text
        assert "<code>17</code>" in response.text
        assert settings.oauth_client_secret not in response.text


@pytest.mark.asyncio
async def test_wiki_returns_404_for_unknown_articles(client: AsyncClient) -> None:
    for path in ("/api/v2/wiki/en/Missing_page", "/api/v2/wiki/en/another/Main_page", "/wiki/Missing_page"):
        assert (await client.get(path)).status_code == 404
