"""The server's connection guide, shared by osu!lazer and the browser."""

from functools import lru_cache
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from markdown_it import MarkdownIt
from pydantic import BaseModel

from app.core.config import get_settings

router = APIRouter()
pages = APIRouter()

MAIN_PAGE = "Main_page"
TITLES = {"en": "Connect to the server", "vi": "Kết nối máy chủ"}
CONTENT = Path(__file__).resolve().parents[2] / "wiki_pages"
RENDERER = MarkdownIt("commonmark", {"html": False})


class WikiPage(BaseModel):
    layout: str
    locale: str
    markdown: str
    path: str
    subtitle: str | None = None
    tags: list[str]
    title: str


@lru_cache(maxsize=len(TITLES))
def _read_guide(locale: str) -> str:
    return (CONTENT / f"{locale}.md").read_text(encoding="utf-8")


def _connection_guide(locale: str) -> WikiPage:
    language = locale.casefold().split("-", 1)[0]
    if language not in TITLES:
        language = "en"

    settings = get_settings()
    markdown = (
        _read_guide(language)
        .replace("{{SERVER_URL}}", settings.api_base_url.rstrip("/"))
        .replace("{{CLIENT_ID}}", settings.oauth_client_id)
    )
    return WikiPage(
        layout="article",
        locale=language,
        markdown=markdown,
        path=MAIN_PAGE,
        tags=["connection", "custom-server"],
        title=TITLES[language],
    )


@router.get("/wiki/{locale}/{page_path:path}", response_model=WikiPage)
def get_wiki_page(locale: str, page_path: str) -> WikiPage:
    if page_path != MAIN_PAGE:
        raise HTTPException(404, "Wiki page not found")
    return _connection_guide(locale)


@pages.get("/wiki", response_class=HTMLResponse, include_in_schema=False)
@pages.get("/wiki/", response_class=HTMLResponse, include_in_schema=False)
@pages.get("/wiki/Main_page", response_class=HTMLResponse, include_in_schema=False)
@pages.get("/wiki/{locale}/Main_page", response_class=HTMLResponse, include_in_schema=False)
def read_wiki_page(locale: str = "vi") -> HTMLResponse:
    page = _connection_guide(locale)
    article = RENDERER.render(page.markdown)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="{page.locale}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(page.title)} · Wiki</title>
  <style>
    :root {{ color-scheme: light dark; font: 16px/1.65 system-ui, sans-serif; }}
    body {{ max-width: 46rem; margin: 2.5rem auto; padding: 0 1.25rem; }}
    nav {{ display: flex; gap: 1rem; justify-content: flex-end; }}
    h1, h2 {{ line-height: 1.25; }}
    h2 {{ margin-top: 2rem; }}
    code {{ overflow-wrap: anywhere; }}
  </style>
</head>
<body>
  <nav aria-label="Language">
    <a lang="vi" hreflang="vi" href="/wiki/vi/Main_page">Tiếng Việt</a>
    <a lang="en" hreflang="en" href="/wiki/en/Main_page">English</a>
  </nav>
  <main><article>{article}</article></main>
</body>
</html>"""
    )
