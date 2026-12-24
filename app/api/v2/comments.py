"""Read and write comment threads consumed by osu!lazer."""

from datetime import UTC, datetime
from html import escape
from typing import Annotated, Literal

from fastapi import APIRouter, Form, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.api.deps import ActiveUser, DbSession, OptionalUser
from app.api.v2.beatmaps import _require_beatmapset
from app.api.v2.schemas import UserCompact
from app.services.beatmaps import BeatmapService
from app.models.community import CommentVote, CommunityComment, NewsPost
from app.models.user import User

router = APIRouter()
pages = APIRouter()
TargetType = Literal["beatmapset", "news_post", "beatmap_discussion"]
PAGE_SIZE = 20


def _target_type(value: str) -> TargetType:
    if value in ("beatmapset", "beatmap_discussion"):
        return value
    if value in ("newspost", "news_post"):
        return "news_post"
    raise HTTPException(404, "Unsupported comment target")


async def _metadata(db: DbSession, kind: TargetType, target_id: int) -> dict:
    if kind == "beatmapset":
        target = await _require_beatmapset(db, target_id)
        return {"id": target_id, "type": kind, "title": f"{target.artist} - {target.title}",
                "url": f"/beatmapsets/{target_id}", "owner_id": target.user_id}
    if kind == "beatmap_discussion":
        service = BeatmapService(db)
        try:
            difficulty = await service.get_beatmap(target_id)
        finally:
            await service.close()
        if difficulty is None or difficulty.beatmapset_id is None:
            raise HTTPException(404, "Difficulty not found")
        target = await _require_beatmapset(db, difficulty.beatmapset_id)
        return {
            "id": target_id, "type": kind,
            "title": f"{target.artist} - {target.title} [{difficulty.version}]",
            "url": f"/beatmapsets/{target.id}/discussion/{target_id}", "owner_id": target.user_id,
        }
    post = await db.get(NewsPost, target_id)
    if post is None or post.published_at.replace(tzinfo=post.published_at.tzinfo or UTC) > datetime.now(UTC):
        raise HTTPException(404, "News post not found")
    return {"id": target_id, "type": kind, "title": post.title, "url": f"/home/news/{post.slug}"}


async def _bundle(
    db: DbSession, kind: TargetType, target_id: int, user_id: int | None,
    *, page: int = 1, parent_id: int | None = None, sort: str = "new",
    comment: CommunityComment | None = None, metadata: dict | None = None,
) -> dict:
    metadata = metadata or await _metadata(db, kind, target_id)
    thread = (CommunityComment.target_type == kind, CommunityComment.target_id == target_id)
    reply = aliased(CommunityComment)
    votes = (
        select(func.count()).select_from(CommentVote).where(CommentVote.comment_id == CommunityComment.id)
        .correlate(CommunityComment).scalar_subquery()
    )
    replies = (
        select(func.count()).select_from(reply).where(reply.parent_id == CommunityComment.id)
        .correlate(CommunityComment).scalar_subquery()
    )
    query = select(CommunityComment, votes, replies).where(*thread)
    if comment is not None:
        query = query.where(CommunityComment.id == comment.id)
    else:
        query = query.where(CommunityComment.parent_id == parent_id)
        if sort == "top":
            query = query.order_by(votes.desc(), CommunityComment.id.desc())
        elif sort == "old":
            query = query.order_by(CommunityComment.id.asc())
        else:
            query = query.order_by(CommunityComment.id.desc())
        query = query.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)
    rows = (await db.execute(query)).all()
    comments = [{
        "id": row.id, "parent_id": row.parent_id, "user_id": row.user_id,
        "message": row.message if row.deleted_at is None else "",
        "message_html": escape(row.message).replace("\n", "<br>") if row.deleted_at is None else "",
        "replies_count": reply_count, "votes_count": vote_count,
        "commentable_type": kind, "commentable_id": target_id, "created_at": row.created_at,
        "updated_at": row.created_at, "deleted_at": row.deleted_at, "pinned": False,
    } for row, vote_count, reply_count in rows[:PAGE_SIZE]]
    ids = [row["id"] for row in comments]
    authors = {row["user_id"] for row in comments if row["user_id"] is not None}
    users = (await db.scalars(select(User).where(User.id.in_(authors)))).all() if authors else []
    user_votes = (await db.scalars(select(CommentVote.comment_id).where(
        CommentVote.user_id == user_id, CommentVote.comment_id.in_(ids),
    ))).all() if user_id is not None and ids else []
    total, roots = (await db.execute(select(
        func.count(), func.count().filter(CommunityComment.parent_id.is_(None)),
    ).where(*thread))).one()
    return {
        "commentable_meta": [metadata], "comments": comments, "included_comments": [],
        "pinned_comments": [], "user_votes": list(user_votes),
        "users": [UserCompact.model_validate(user) for user in users],
        "total": total, "top_level_count": roots, "has_more": len(rows) > PAGE_SIZE,
        "has_more_id": ids[-1] if len(rows) > PAGE_SIZE else None, "user_follow": False,
    }


@router.get("/comments")
async def get_comments(
    db: DbSession, user: OptionalUser, commentable_type: str, commentable_id: int,
    parent_id: int | None = None, page: int = Query(1, ge=1, le=10000),
    sort: Literal["new", "old", "top"] = "new",
) -> dict:
    return await _bundle(db, _target_type(commentable_type), commentable_id, user.id if user else None,
                         parent_id=parent_id or None, page=page, sort=sort)


@router.post("/comments")
async def post_comment(
    db: DbSession, user: ActiveUser,
    kind: Annotated[str, Form(alias="comment[commentable_type]")],
    target_id: Annotated[int, Form(alias="comment[commentable_id]")],
    message: Annotated[str, Form(alias="comment[message]", min_length=1, max_length=4000)],
    parent_id: Annotated[int | None, Form(alias="comment[parent_id]")] = None,
) -> dict:
    if user.silenced_until is not None and user.silenced_until.replace(
        tzinfo=user.silenced_until.tzinfo or UTC,
    ) > datetime.now(UTC):
        raise HTTPException(403, "Account is temporarily silenced")
    kind = _target_type(kind)
    metadata = await _metadata(db, kind, target_id)
    message = message.strip()
    if not message:
        raise HTTPException(422, "Comment cannot be blank")
    parent_id = parent_id or None
    if parent_id is not None:
        parent = await db.get(CommunityComment, parent_id)
        if parent is None or (parent.target_type, parent.target_id) != (kind, target_id):
            raise HTTPException(422, "Parent comment does not belong to this thread")
        if parent.deleted_at is not None:
            raise HTTPException(409, "Cannot reply to a deleted comment")
    comment = CommunityComment(target_type=kind, target_id=target_id, parent_id=parent_id,
                               user_id=user.id, message=message)
    db.add(comment)
    await db.flush()
    return await _bundle(db, kind, target_id, user.id, comment=comment, metadata=metadata)


async def _get_comment(db: DbSession, comment_id: int) -> CommunityComment:
    comment = await db.scalar(select(CommunityComment).where(CommunityComment.id == comment_id).with_for_update())
    if comment is None:
        raise HTTPException(404, "Comment not found")
    return comment


@router.delete("/comments/{comment_id}")
async def delete_comment(db: DbSession, user: ActiveUser, comment_id: int) -> dict:
    comment = await _get_comment(db, comment_id)
    if comment.user_id != user.id and not user.is_moderator:
        raise HTTPException(403, "Only the author or a moderator can delete this comment")
    if comment.deleted_at is None:
        comment.deleted_at = datetime.now(UTC)
        comment.message = ""
    await db.flush()
    return await _bundle(db, comment.target_type, comment.target_id, user.id, comment=comment)


async def _vote(db: DbSession, user_id: int, comment_id: int, enabled: bool) -> dict:
    comment = await _get_comment(db, comment_id)
    if comment.deleted_at is not None:
        raise HTTPException(404, "Comment not found")
    vote = await db.get(CommentVote, (comment_id, user_id))
    if enabled and vote is None:
        db.add(CommentVote(comment_id=comment_id, user_id=user_id))
    elif not enabled and vote is not None:
        await db.delete(vote)
    await db.flush()
    return await _bundle(db, comment.target_type, comment.target_id, user_id, comment=comment)


@router.post("/comments/{comment_id}/vote")
async def add_vote(db: DbSession, user: ActiveUser, comment_id: int) -> dict:
    return await _vote(db, user.id, comment_id, True)


@router.delete("/comments/{comment_id}/vote")
async def remove_vote(db: DbSession, user: ActiveUser, comment_id: int) -> dict:
    return await _vote(db, user.id, comment_id, False)


@pages.get("/beatmapsets/{set_id}/discussion/{beatmap_id}", response_class=HTMLResponse, include_in_schema=False)
async def view_discussion(
    db: DbSession, set_id: int, beatmap_id: int, page: int = Query(1, ge=1, le=10000),
    parent_id: int | None = Query(None, ge=1),
) -> HTMLResponse:
    metadata = await _metadata(db, "beatmap_discussion", beatmap_id)
    base = f"/beatmapsets/{set_id}/discussion/{beatmap_id}"
    if metadata["url"] != base:
        raise HTTPException(404, "Difficulty does not belong to this beatmapset")
    if parent_id is not None:
        parent = await db.get(CommunityComment, parent_id)
        if parent is None or (parent.target_type, parent.target_id) != ("beatmap_discussion", beatmap_id):
            raise HTTPException(404, "Discussion post not found")
    thread = await _bundle(db, "beatmap_discussion", beatmap_id, None, page=page, parent_id=parent_id,
                           metadata=metadata)
    names = {user.id: user.username for user in thread["users"]}
    title = escape(metadata["title"])
    items = []
    for comment in thread["comments"]:
        author = escape(names.get(comment["user_id"], "Unknown user"))
        message = comment["message_html"] if not comment["deleted_at"] else "[Deleted]"
        replies = (f'<a href="{base}?parent_id={comment["id"]}">Replies ({comment["replies_count"]})</a>'
                   if comment["replies_count"] else "")
        items.append(f"<article><h2>{author}</h2><p>{message}</p>{replies}</article>")
    link = ""
    if thread["has_more"] and page < 10000:
        parent_query = f"&amp;parent_id={parent_id}" if parent_id is not None else ""
        link = f'<a href="{base}?page={page + 1}{parent_query}">Next page</a>'
    listing = "".join(items) if items else "<p>No posts yet.</p>"
    return HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title>'
        f'<main><h1>{title}</h1><a href="{base}">Discussion</a>{listing}{link}</main></html>'
    )
