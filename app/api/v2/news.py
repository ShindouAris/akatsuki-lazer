"""News feed and article routes for the configured server."""

from datetime import UTC, datetime
from html import escape

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import extract, select

from app.api.deps import DbSession
from app.models.community import NewsPost

router = APIRouter()
pages = APIRouter()


def _summary(post: NewsPost) -> dict:
    return {
        "id": post.id, "slug": post.slug, "title": post.title, "author": post.author,
        "first_image": post.first_image, "preview": " ".join(post.body.split())[:240],
        "published_at": post.published_at, "updated_at": post.updated_at,
    }


@router.get("/news")
async def list_news(
    db: DbSession, year: int | None = Query(None, ge=1, le=9999),
    cursor_string: int | None = Query(None, ge=1),
) -> dict:
    now = datetime.now(UTC)
    visible = NewsPost.published_at <= now
    year_expression = extract("year", NewsPost.published_at)
    years_query = select(year_expression).where(visible).distinct().order_by(year_expression.desc())
    years = [int(value) for value in await db.scalars(years_query)]
    current_year = year if year is not None else (years[0] if years else now.year)
    query = select(NewsPost).where(visible, year_expression == current_year)
    order = (NewsPost.published_at.desc(), NewsPost.id.desc())
    sidebar = (await db.scalars(query.order_by(*order).limit(12))).all()
    if cursor_string is not None:
        cursor = await db.get(NewsPost, cursor_string)
        if cursor is None or cursor.published_at.year != current_year:
            raise HTTPException(422, "Invalid news cursor")
        query = query.where(
            (NewsPost.published_at < cursor.published_at)
            | ((NewsPost.published_at == cursor.published_at) & (NewsPost.id < cursor.id))
        )
    rows = (await db.scalars(query.order_by(*order).limit(13))).all()
    return {
        "news_posts": [_summary(post) for post in rows[:12]],
        "news_sidebar": {
            "current_year": current_year, "years": years or [current_year],
            "news_posts": [_summary(post) for post in sidebar],
        },
        "cursor_string": str(rows[11].id) if len(rows) > 12 else None,
    }


async def _article(db: DbSession, slug: str) -> NewsPost:
    row = await db.scalar(select(NewsPost).where(NewsPost.slug == slug, NewsPost.published_at <= datetime.now(UTC)))
    if row is None:
        raise HTTPException(404, "News post not found")
    return row


@router.get("/news/{slug}")
async def get_news(db: DbSession, slug: str) -> dict:
    post = await _article(db, slug)
    return {**_summary(post), "content": post.body}


@pages.get("/home/news/{slug}", response_class=HTMLResponse, include_in_schema=False)
async def read_news(db: DbSession, slug: str) -> HTMLResponse:
    post = await _article(db, slug)
    title = escape(post.title)
    paragraphs = "".join(f"<p>{escape(line)}</p>" for line in post.body.splitlines() if line.strip())
    return HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title>'
        f'<main><article><h1>{title}</h1><p>{escape(post.author)}</p>{paragraphs}</article></main></html>'
    )
