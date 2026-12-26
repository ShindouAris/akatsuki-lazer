"""Local community teams and open membership."""

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import ActiveUser, DbSession
from app.api.v2.schemas import UserCompact
from app.models.community import CommunityTeam, CommunityTeamMember
from app.models.user import GameMode, User, UserStatistics

router = APIRouter()
TEAM_LIMIT = 50
RULESETS = {"osu": 0, "taiko": 1, "fruits": 2, "mania": 3}


class TeamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    short_name: str = Field(pattern=r"^[A-Za-z0-9]{2,8}$")
    description: str = Field(default="", max_length=2000)
    default_ruleset_id: int = Field(default=0, ge=0, le=3)
    is_open: bool = True


def _summary(team: CommunityTeam) -> dict:
    return {
        "id": team.id, "name": team.name, "short_name": team.short_name, "description": team.description,
        "default_ruleset_id": team.default_ruleset_id, "is_open": team.is_open,
        "created_at": team.created_at, "url": None,
    }


async def user_team(db: DbSession, user_id: int) -> dict | None:
    team = await db.scalar(select(CommunityTeam).join(
        CommunityTeamMember, CommunityTeam.id == CommunityTeamMember.team_id,
    ).where(CommunityTeamMember.user_id == user_id))
    return _summary(team) if team else None


@router.get("/teams/{lookup}")
@router.get("/teams/{lookup}/", include_in_schema=False)
@router.get("/teams/{lookup}/{ruleset}")
async def get_team(db: DbSession, lookup: str, ruleset: str | None = None) -> dict:
    if lookup.startswith("@"):
        team = await db.scalar(select(CommunityTeam).where(CommunityTeam.short_name == lookup[1:].upper()))
    elif lookup.isascii() and lookup.isdecimal() and len(lookup) <= 9:
        team = await db.get(CommunityTeam, int(lookup))
    else:
        team = None
    if team is None:
        raise HTTPException(404, "Team not found")
    mode = RULESETS.get(ruleset) if ruleset is not None else team.default_ruleset_id
    if mode is None:
        raise HTTPException(404, "Ruleset not found")
    members = (await db.scalars(select(User).join(CommunityTeamMember, CommunityTeamMember.user_id == User.id)
        .where(CommunityTeamMember.team_id == team.id).order_by(User.id))).all()
    leader = next((u for u in members if u.id == team.leader_id), None)
    ids = [user.id for user in members if not user.is_restricted]
    play_count, ranked_score, performance = (await db.execute(select(
        func.sum(UserStatistics.play_count), func.sum(UserStatistics.ranked_score), func.sum(UserStatistics.pp),
    ).where(UserStatistics.user_id.in_(ids), UserStatistics.mode == GameMode(mode), UserStatistics.variant == 0))).one()
    return {
        **_summary(team), "members": [UserCompact.model_validate(u) for u in members],
        "leader": UserCompact.model_validate(leader) if leader else None, "empty_slots": TEAM_LIMIT - len(members),
        "statistics": {
            "play_count": play_count or 0, "ranked_score": int(ranked_score or 0),
            "performance": round(performance or 0), "rank": None,
        },
    }


@router.post("/teams", status_code=201)
async def create_team(db: DbSession, user: ActiveUser, body: TeamCreate) -> dict:
    if not body.name.strip():
        raise HTTPException(422, "Team name cannot be blank")
    try:
        async with db.begin_nested():
            team = CommunityTeam(
                name=body.name.strip(), short_name=body.short_name.upper(), description=body.description,
                leader_id=user.id, default_ruleset_id=body.default_ruleset_id, is_open=body.is_open,
            )
            db.add(team)
            await db.flush()
            db.add(CommunityTeamMember(team_id=team.id, user_id=user.id))
            await db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Team tag already exists or you are already on a team") from exc
    return _summary(team)


@router.put("/teams/{team_id}/membership", status_code=204)
async def join_team(db: DbSession, user: ActiveUser, team_id: int) -> Response:
    team = await db.scalar(select(CommunityTeam).where(CommunityTeam.id == team_id).with_for_update())
    if team is None:
        raise HTTPException(404, "Team not found")
    member = await db.get(CommunityTeamMember, user.id)
    if member and member.team_id == team_id:
        return Response(status_code=204)
    if member or not team.is_open:
        raise HTTPException(409, "Team membership is unavailable")
    count = await db.scalar(select(func.count()).select_from(CommunityTeamMember).where(
        CommunityTeamMember.team_id == team_id,
    ))
    if count is None:
        raise HTTPException(500, "Internal Server Error")
    if count >= TEAM_LIMIT:
        raise HTTPException(409, "Team is full")
    try:
        async with db.begin_nested():
            db.add(CommunityTeamMember(team_id=team_id, user_id=user.id))
            await db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "You are already on a team") from exc
    return Response(status_code=204)


@router.delete("/teams/{team_id}/membership", status_code=204)
async def leave_team(db: DbSession, user: ActiveUser, team_id: int) -> Response:
    team = await db.scalar(select(CommunityTeam).where(CommunityTeam.id == team_id).with_for_update())
    member = await db.get(CommunityTeamMember, user.id)
    if team and member and member.team_id == team_id:
        if team.leader_id == user.id:
            successor = await db.scalar(select(CommunityTeamMember.user_id).where(
                CommunityTeamMember.team_id == team_id, CommunityTeamMember.user_id != user.id,
            ).order_by(CommunityTeamMember.user_id).limit(1))
            if successor is None:
                await db.delete(team)
            else:
                team.leader_id = successor
        await db.delete(member)
        await db.flush()
    return Response(status_code=204)
