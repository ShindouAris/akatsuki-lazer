import httpx
import pytest
from fastapi import FastAPI

from app.api.v2 import verification
from app.core.config import get_settings
from app.core.operability import PublicHTTPMiddleware
from app.core.security import create_token_pair
from app.services.user_service import create_user

API = "/api/v2"


def auth(user):
    return {"Authorization": "Bearer " + create_token_pair(user.id, ["*"]).access_token}


@pytest.mark.asyncio
async def test_moderation_and_refresh_token_scope(client, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "internal_api_key", "moderation-test-key")
    operator = await create_user(db_session, "operator", "operator@example.test", "password123")
    player = await create_user(db_session, "player", "player@example.test", "password123")
    operator.is_moderator = True
    await db_session.commit()
    player_token = create_token_pair(player.id, ["*"])
    refresh_headers = {"Authorization": "Bearer " + player_token.refresh_token}
    assert (await client.get(f"{API}/me", headers=refresh_headers)).status_code == 401
    access_as_refresh = await client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": player_token.access_token,
    })
    assert access_as_refresh.status_code == 401
    shell = await client.get("/admin")
    assert "Content-Security-Policy" in shell.headers and "Account action" in shell.text
    assert (await client.get(f"{API}/admin/overview", headers=auth(player))).status_code == 403
    for _ in range(2):
        report = await client.post(f"{API}/reports", headers=auth(operator), data={
            "reportable_type": "user", "reportable_id": player.id, "reason": "Other",
        })
        assert report.status_code == 204, report.text
    queue = (await client.get(f"{API}/admin/reports", headers=auth(operator))).json()["reports"]
    assert len(queue) == 1

    sanctions = f"{API}/admin/users/{player.id}/sanctions"
    silence = await client.post(sanctions, headers=auth(operator), json={
        "action": "silence", "reason": "Review", "minutes": 10,
    })
    assert silence.status_code == 201
    blocked = await client.post(f"{API}/comments", headers=auth(player), data={
        "comment[commentable_type]": "beatmapset", "comment[commentable_id]": 1, "comment[message]": "blocked",
    })
    assert blocked.status_code == 403
    restricted = await client.post(sanctions, headers=auth(operator), json={"action": "restrict", "reason": "Review"})
    assert restricted.status_code == 201
    assert (await client.get(f"{API}/me", headers=auth(player))).status_code == 401
    access = f"/internal/multiplayer/users/{player.id}/access"
    assert (await client.get(access, headers={"X-Internal-Key": "moderation-test-key"})).status_code == 403
    assert (await client.post(sanctions, headers=auth(operator),
                              json={"action": "unrestrict", "reason": "Resolved"})).status_code == 201
    assert (await client.get(access, headers={"X-Internal-Key": "moderation-test-key"})).status_code == 204
    assert (await client.put(f'{API}/admin/reports/{queue[0]["id"]}/review', headers=auth(operator))).status_code == 204


@pytest.mark.asyncio
async def test_email_verification_code_is_single_use(client, db_session, monkeypatch):
    sent = []
    monkeypatch.setattr(get_settings(), "email_verification_required", True)
    monkeypatch.setattr(verification, "_send", lambda address, token: sent.append((address, token)))
    form = {"user[username]": "newplayer", "user[user_email]": "new@example.test", "user[password]": "password123"}
    assert (await client.post("/users", data=form)).status_code == 200
    assert len(sent) == 1
    login = {"grant_type": "password", "username": "newplayer", "password": "password123"}
    assert (await client.post("/oauth/token", data=login)).status_code == 403
    assert (await client.post("/verify-email", data={"code": sent[0][1]})).status_code == 200
    assert (await client.post("/verify-email", data={"code": sent[0][1]})).status_code == 422
    assert (await client.post("/oauth/token", data=login)).status_code == 200


@pytest.mark.asyncio
async def test_rate_limiter_returns_retry_after(monkeypatch):
    class FakeRedis:
        count = 0

        async def eval(self, script, key_count, key, ttl):
            assert key_count == 1 and "auth:" in key
            self.count += 1
            return self.count, ttl

    monkeypatch.setattr(get_settings(), "auth_rate_limit_requests", 1)
    local = FastAPI()
    local.state.rate_limit_redis = FakeRedis()
    local.add_middleware(PublicHTTPMiddleware)

    @local.post("/oauth/token")
    async def login():
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=local), base_url="http://test") as http:
        assert (await http.post("/oauth/token")).status_code == 200
        blocked = await http.post("/oauth/token", headers={"X-Forwarded-For": "192.0.2.1"})
        assert blocked.status_code == 429
        assert blocked.headers["Retry-After"] == str(get_settings().auth_rate_limit_window_seconds)
