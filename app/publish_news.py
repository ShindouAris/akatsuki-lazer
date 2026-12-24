"""Publish a local text article in the server's news feed."""

import argparse
import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models.community import NewsPost


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    parser.add_argument("title")
    parser.add_argument("author")
    parser.add_argument("file", type=Path)
    parser.add_argument("--first-image")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.slug) or len(args.slug) > 160:
        parser.error("Use a lowercase, hyphen-separated slug of at most 160 characters")
    if not (1 <= len(args.title.strip()) <= 255 and 1 <= len(args.author.strip()) <= 120):
        parser.error("Title and author must fit the database fields")
    if args.first_image and not args.first_image.startswith(("https://", "http://")):
        parser.error("The first image must be an HTTP or HTTPS URL")
    body = args.file.read_text(encoding="utf-8").strip()
    if not body:
        parser.error("Article text cannot be empty")
    now = datetime.now(UTC)
    async with async_session_maker() as db:
        post = await db.scalar(select(NewsPost).where(NewsPost.slug == args.slug))
        if post is None:
            post = NewsPost(slug=args.slug, published_at=now)
            db.add(post)
        post.title = args.title.strip()
        post.author = args.author.strip()
        post.body = body
        post.first_image = args.first_image
        post.updated_at = now
        await db.commit()
        print(f"/home/news/{args.slug}")


if __name__ == "__main__":
    asyncio.run(main())
