"""Report intake and moderator-only account operations."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import ActiveUser, DbSession
from app.models.community import CommunityComment
from app.models.moderation import ModerationAction, PlayerReport
from app.models.user import User, UserStatistics
from app.services.leaderboard import LeaderboardEntry, get_leaderboard
from app.services.variant import Variant

router = APIRouter()
pages = APIRouter(include_in_schema=False)


@pages.get("/admin", response_class=HTMLResponse)
async def dashboard() -> HTMLResponse:
    nonce = token_urlsafe(24)
    page = Path(__file__).with_name("moderation_dashboard.html").read_text(encoding="utf-8-sig")
    return HTMLResponse(page.replace("__NONCE__", nonce), headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
    })


async def _moderator(user: ActiveUser) -> User:
    if not user.is_moderator:
        raise HTTPException(403, "Moderator access required")
    return user


Moderator = Annotated[User, Depends(_moderator)]


@router.post("/reports", status_code=204)
async def report(
    db: DbSession, user: ActiveUser,
    reportable_type: Annotated[Literal["comment", "user"], Form()],
    reportable_id: Annotated[int, Form(gt=0)],
    reason: Annotated[str, Form(min_length=1, max_length=80)],
    comments: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    model = CommunityComment if reportable_type == "comment" else User
    subject = await db.get(model, reportable_id)
    if subject is None or (isinstance(subject, CommunityComment) and subject.deleted_at is not None):
        raise HTTPException(404, "Report subject not found")
    if (subject.user_id if isinstance(subject, CommunityComment) else subject.id) == user.id:
        raise HTTPException(422, "Cannot report yourself")
    if not reason.strip():
        raise HTTPException(422, "A report reason is required")
    try:
        async with db.begin_nested():
            db.add(PlayerReport(
                reporter_id=user.id, subject_type=reportable_type, subject_id=reportable_id,
                reason=reason.strip(), details=comments.strip(),
            ))
            await db.flush()
    except IntegrityError:
        # The same report may be retried by the client.
        return Response(status_code=204)
    return Response(status_code=204)


@router.get("/admin/overview")
async def overview(db: DbSession, moderator: Moderator) -> dict:
    return {
        "users": await db.scalar(select(func.count()).select_from(User)),
        "restricted_users": await db.scalar(select(func.count()).select_from(User).where(User.is_restricted.is_(True))),
        "open_reports": await db.scalar(select(func.count()).select_from(PlayerReport).where(PlayerReport.reviewed_at.is_(None))),
    }


@router.get("/admin/reports")
async def reports(
    db: DbSession, moderator: Moderator,
    before: int | None = Query(None, gt=0), limit: int = Query(50, ge=1, le=100), reviewed: bool = False,
) -> dict:
    query = select(PlayerReport).where(PlayerReport.reviewed_at.is_not(None) if reviewed else PlayerReport.reviewed_at.is_(None))
    if before is not None:
        query = query.where(PlayerReport.id < before)
    rows = (await db.scalars(query.order_by(PlayerReport.id.desc()).limit(limit + 1))).all()
    return {
        "reports": [{
            "id": row.id, "reporter_id": row.reporter_id, "reportable_type": row.subject_type,
            "reportable_id": row.subject_id, "reason": row.reason, "comments": row.details,
            "created_at": row.created_at, "reviewed_at": row.reviewed_at, "reviewer_id": row.reviewer_id,
        } for row in rows[:limit]],
        "next_before": rows[limit - 1].id if len(rows) > limit else None,
    }


@router.put("/admin/reports/{report_id}/review", status_code=204)
async def review_report(db: DbSession, moderator: Moderator, report_id: int) -> Response:
    row = await db.scalar(select(PlayerReport).where(PlayerReport.id == report_id).with_for_update())
    if row is None:
        raise HTTPException(404, "Report not found")
    if row.reviewed_at is None:
        row.reviewed_at = datetime.now(UTC)
        row.reviewer_id = moderator.id
    return Response(status_code=204)


class SanctionRequest(BaseModel):
    action: Literal["restrict", "ban", "unrestrict", "silence", "unsilence"]
    reason: str = Field(min_length=1, max_length=2000)
    minutes: int | None = Field(default=None, ge=1, le=525600)


@router.post("/admin/users/{user_id}/sanctions", status_code=201)
async def sanction(db: DbSession, moderator: Moderator, user_id: int, body: SanctionRequest) -> dict:
    user = await db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise HTTPException(404, "User not found")
    if user.is_moderator or user.id == moderator.id:
        raise HTTPException(403, "Moderator accounts can only be changed by the server operator")
    if not body.reason.strip() or ((body.action == "silence") != (body.minutes is not None)):
        raise HTTPException(422, "A reason is required; only silence accepts a duration")
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes is not None else None
    if body.action in ("restrict", "ban", "unrestrict"):
        user.is_restricted = body.action != "unrestrict"
    else:
        user.silenced_until = until
    action = ModerationAction(moderator_id=moderator.id, user_id=user.id, action=body.action,
                              reason=body.reason.strip(), until=until)
    db.add(action)
    await db.commit()
    leaderboard = get_leaderboard()
    synced = None
    if body.action in ("restrict", "ban", "unrestrict") and leaderboard is not None:
        rows = (await db.scalars(select(UserStatistics).where(UserStatistics.user_id == user.id))).all()
        synced = True
        for row in rows:
            try:
                await leaderboard.apply(LeaderboardEntry(
                    row.mode, user.id, user.country_acronym, row.pp or 0,
                    not user.is_restricted and not user.is_bot, Variant(row.variant),
                ))
            except Exception:
                # SQL is the source of truth; tell the caller to reconcile the cached board.
                synced = False
    return {"id": action.id, "action": action.action, "until": until, "leaderboard_synced": synced}
