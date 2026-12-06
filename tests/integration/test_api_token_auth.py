"""Bearer-token authentication and the audit fields it records (MCP server PR 1)."""

import json
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, select

from src import api_tokens
from src.auth import hash_password
from src.models import ApiToken, Job, Run, User


def _mk_user(engine, name, *, admin=False, active=True):
    with Session(engine) as s:
        u = User(username=name, password_hash=hash_password("password123"), is_admin=admin,
                 is_active=active, allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        return u.id


def _token(engine, user_id, scopes="read,run"):
    with Session(engine) as s:
        _, plain = api_tokens.create(s, s.get(User, user_id), "t", scopes)
    return plain


def _h(plain):
    return {"Authorization": f"Bearer {plain}"}


@pytest.fixture
def no_launch(mocker):
    mocker.patch("src.automation.launcher._run_in_background", new=AsyncMock())


@pytest.fixture
def alice(test_engine):
    return _mk_user(test_engine, "alice")


async def test_bearer_reads(anon_client, test_engine, alice):
    resp = await anon_client.get("/api/runs", headers=_h(_token(test_engine, alice)))
    assert resp.status_code == 200


async def test_bearer_me(anon_client, test_engine, alice):
    resp = await anon_client.get("/api/auth/me", headers=_h(_token(test_engine, alice)))
    assert resp.status_code == 200 and resp.json()["username"] == "alice"


@pytest.mark.parametrize("header", ["Bearer aas_nope", "Bearer ", "Bearer xyz"])
async def test_invalid_bearer_is_401_even_with_a_session(client, header):
    # `client` is logged in (session cookie); a bad token must not fall back to it.
    resp = await client.get("/api/runs", headers={"Authorization": header})
    assert resp.status_code == 401


async def test_invalid_bearer_is_401_in_desktop_mode(anon_client, seed_admin, monkeypatch):
    monkeypatch.setenv("DESKTOP_MODE", "1")
    assert (await anon_client.get("/api/runs")).status_code == 200
    resp = await anon_client.get("/api/runs", headers={"Authorization": "Bearer aas_bad"})
    assert resp.status_code == 401


async def test_inactive_user_token_is_401(anon_client, test_engine):
    uid = _mk_user(test_engine, "gone", active=False)
    resp = await anon_client.get("/api/runs", headers=_h(_token(test_engine, uid)))
    assert resp.status_code == 401


async def test_revoked_token_is_401(anon_client, test_engine, alice):
    plain = _token(test_engine, alice)
    with Session(test_engine) as s:
        tok = api_tokens.lookup(s, plain)
        from datetime import UTC, datetime
        tok.revoked_at = datetime.now(UTC)
        s.add(tok)
        s.commit()
    assert (await anon_client.get("/api/runs", headers=_h(plain))).status_code == 401


async def test_kill_switch(anon_client, test_engine, alice, monkeypatch):
    plain = _token(test_engine, alice)
    monkeypatch.setenv("API_TOKENS_ENABLED", "0")
    assert (await anon_client.get("/api/runs", headers=_h(plain))).status_code == 401


async def test_read_only_token_cannot_write(anon_client, test_engine, alice):
    plain = _token(test_engine, alice, scopes="read")
    resp = await anon_client.post("/api/jobs", headers=_h(plain), json={
        "name": "x", "job_type": "hacker_news_digest", "payload": {}})
    assert resp.status_code == 403 and "run" in resp.json()["detail"]


async def test_run_only_token_cannot_read(anon_client, test_engine, alice):
    plain = _token(test_engine, alice, scopes="run")
    assert (await anon_client.get("/api/runs", headers=_h(plain))).status_code == 403


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/admin/users"),
    ("DELETE", "/api/runs"),
    ("POST", "/api/uploads"),
])
async def test_token_refused_on_write_routes_outside_the_allowlist(
    anon_client, test_engine, method, path
):
    uid = _mk_user(test_engine, "root", admin=True)
    resp = await anon_client.request(method, path, headers=_h(_token(test_engine, uid)))
    assert resp.status_code == 403, f"{method} {path} → {resp.status_code}"
    # Refused by the token allowlist itself, not by some other 403 on the route.
    assert resp.json()["detail"] == "This endpoint is not available to API tokens"


def test_token_write_allowlist_matches_real_routes():
    """Every allowlisted (method, template) must exist, or a renamed route silently
    drops out of the allowlist (and a typo could widen it on a later rename)."""
    from src.main import app

    routes = {(m, r.path) for r in app.routes for m in getattr(r, "methods", None) or ()}
    assert api_tokens.TOKEN_WRITE_ROUTES <= routes


async def test_scheduled_run_records_schedule_trigger(anon_client, test_engine, alice, no_launch):
    from src.automation.launcher import launch_run

    with Session(test_engine) as s:
        job = Job(name="cron", job_type="hacker_news_digest", payload="{}", created_by=alice)
        s.add(job)
        s.commit()
        s.refresh(job)
    run_id = launch_run(job.id, job.job_type, {}, user_id=alice, trigger="schedule")
    with Session(test_engine) as s:
        run = s.get(Run, run_id)
        assert run.trigger == "schedule" and run.api_token_id is None


async def test_token_cannot_manage_tokens(anon_client, test_engine, alice):
    plain = _token(test_engine, alice)
    assert (await anon_client.get("/api/tokens", headers=_h(plain))).status_code == 403
    with Session(test_engine) as s:
        tid = s.exec(select(ApiToken)).first().id
    resp = await anon_client.delete(f"/api/tokens/{tid}", headers=_h(plain))
    assert resp.status_code == 403


async def test_session_lists_and_revokes_own_tokens(client, test_engine, seed_admin, alice):
    plain = _token(test_engine, alice)
    resp = await client.get("/api/tokens")  # admin sees everyone's
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1 and "token_hash" not in body[0] and body[0]["scopes"] == ["read", "run"]
    assert (await client.delete(f"/api/tokens/{body[0]['id']}")).status_code == 204
    assert (await client.get("/api/runs", headers=_h(plain))).status_code == 401


async def test_non_admin_cannot_see_or_revoke_others_tokens(anon_client, test_engine, alice):
    bob = _mk_user(test_engine, "bob")
    _token(test_engine, bob)
    await anon_client.post("/api/auth/login", json={"username": "alice", "password": "password123"})
    assert (await anon_client.get("/api/tokens")).json() == []
    with Session(test_engine) as s:
        tid = s.exec(select(ApiToken)).first().id
    assert (await anon_client.delete(f"/api/tokens/{tid}")).status_code == 404


async def test_token_run_records_trigger_and_source(anon_client, test_engine, alice, no_launch):
    plain = _token(test_engine, alice)
    resp = await anon_client.post("/api/jobs", headers=_h(plain), json={
        "name": "mcp: hn", "job_type": "hacker_news_digest", "payload": {"limit": 5}})
    assert resp.status_code == 201
    job_id = resp.json()["id"]
    assert resp.json()["source"] == "api"
    resp = await anon_client.post(f"/api/jobs/{job_id}/run", headers=_h(plain))
    assert resp.status_code == 202
    with Session(test_engine) as s:
        run = s.get(Run, resp.json()["run_id"])
        tok = api_tokens.lookup(s, plain)
        assert run.trigger == "api" and run.api_token_id == tok.id and run.user_id == alice
        assert tok.last_used_at is not None
    runs = (await anon_client.get("/api/runs", headers=_h(plain))).json()
    assert runs[0]["trigger"] == "api"


async def test_session_run_is_manual(client, test_engine, no_launch):
    resp = await client.post("/api/jobs", json={
        "name": "ui", "job_type": "hacker_news_digest", "payload": {}})
    assert resp.json()["source"] == "ui"
    run_id = (await client.post(f"/api/jobs/{resp.json()['id']}/run")).json()["run_id"]
    with Session(test_engine) as s:
        run = s.get(Run, run_id)
        assert run.trigger == "manual" and run.api_token_id is None


async def test_api_job_reused_for_identical_payload(anon_client, test_engine, alice):
    plain = _token(test_engine, alice)
    body = {"name": "mcp: hn", "job_type": "hacker_news_digest", "payload": {"limit": 5}}
    first = await anon_client.post("/api/jobs", headers=_h(plain), json=body)
    again = await anon_client.post("/api/jobs", headers=_h(plain), json=body)
    other = await anon_client.post("/api/jobs", headers=_h(plain),
                                   json={**body, "payload": {"limit": 6}})
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert other.status_code == 201 and other.json()["id"] != first.json()["id"]


async def test_api_jobs_hidden_from_list_by_default(anon_client, test_engine, alice):
    plain = _token(test_engine, alice)
    await anon_client.post("/api/jobs", headers=_h(plain), json={
        "name": "mcp", "job_type": "hacker_news_digest", "payload": {}})
    with Session(test_engine) as s:
        s.add(Job(name="mine", job_type="hacker_news_digest", payload="{}", created_by=alice))
        s.commit()
    names = [j["name"] for j in (await anon_client.get("/api/jobs", headers=_h(plain))).json()]
    assert names == ["mine"]
    resp = await anon_client.get("/api/jobs?include_api=1", headers=_h(plain))
    assert sorted(j["name"] for j in resp.json()) == ["mcp", "mine"]


async def test_token_cannot_set_a_schedule(anon_client, test_engine, alice):
    plain = _token(test_engine, alice)
    resp = await anon_client.post("/api/jobs", headers=_h(plain), json={
        "name": "x", "job_type": "hacker_news_digest", "payload": {}, "schedule": "0 8 * * *"})
    assert resp.status_code == 403
    with Session(test_engine) as s:
        s.add(Job(name="j", job_type="hacker_news_digest", payload=json.dumps({}),
                  created_by=alice))
        s.commit()
        jid = s.exec(select(Job)).first().id
    resp = await anon_client.patch(f"/api/jobs/{jid}", headers=_h(plain),
                                   json={"schedule": "0 8 * * *"})
    assert resp.status_code == 403
    resp = await anon_client.patch(f"/api/jobs/{jid}", headers=_h(plain), json={"name": "ok"})
    assert resp.status_code == 200 and resp.json()["name"] == "ok"
