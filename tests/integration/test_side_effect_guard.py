"""API tokens can only dry-run side-effecting automations (MCP PR 3, design §4.4.1)."""

import json
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, select

from src import api_tokens, rate_limit
from src.auth import hash_password
from src.models import Job, Run, User


@pytest.fixture(autouse=True)
def _env(mocker):
    mocker.patch("src.automation.launcher._run_in_background", new=AsyncMock())
    rate_limit.reset()
    yield
    rate_limit.reset()


@pytest.fixture
def alice(test_engine):
    with Session(test_engine) as s:
        u = User(username="alice", password_hash=hash_password("password123"),
                 is_active=True, allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        _, plain = api_tokens.create(s, u, "t", "read,run")
        return {"id": u.id, "h": {"Authorization": f"Bearer {plain}"}}


def _job(engine, owner, job_type, payload):
    with Session(engine) as s:
        j = Job(name="j", job_type=job_type, payload=json.dumps(payload), created_by=owner)
        s.add(j)
        s.commit()
        s.refresh(j)
        return j.id


def _runs(engine):
    with Session(engine) as s:
        return s.exec(select(Run)).all()


GH = {"boards": "acme", "keywords": "engineer", "first_name": "A", "last_name": "B",
      "email": "a@example.com"}


async def test_token_dry_run_allowed(anon_client, test_engine, alice):
    resp = await anon_client.post("/api/jobs", headers=alice["h"], json={
        "name": "gh", "job_type": "greenhouse_apply", "payload": {**GH, "dry_run": True}})
    assert resp.status_code == 201, resp.text
    resp = await anon_client.post(f"/api/jobs/{resp.json()['id']}/run", headers=alice["h"])
    assert resp.status_code == 202
    assert len(_runs(test_engine)) == 1


@pytest.mark.parametrize("payload", [{**GH, "dry_run": False}, GH])
async def test_token_real_submit_refused_on_create(anon_client, test_engine, alice, payload):
    resp = await anon_client.post("/api/jobs", headers=alice["h"], json={
        "name": "gh", "job_type": "greenhouse_apply", "payload": payload})
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "safe_mode_required"
    with Session(test_engine) as s:
        assert s.exec(select(Job)).all() == []


async def test_token_cannot_trigger_a_real_job_made_in_the_ui(anon_client, test_engine, alice):
    jid = _job(test_engine, alice["id"], "seek_apply", {"keywords": "x", "dry_run": False})
    resp = await anon_client.post(f"/api/jobs/{jid}/run", headers=alice["h"])
    assert resp.status_code == 403 and resp.json()["detail"]["code"] == "safe_mode_required"
    assert _runs(test_engine) == []


async def test_session_can_still_run_for_real(client, test_engine, seed_admin):
    jid = _job(test_engine, seed_admin.id, "greenhouse_apply", {**GH, "dry_run": False})
    assert (await client.post(f"/api/jobs/{jid}/run")).status_code == 202


@pytest.mark.parametrize("job_type", ["email_sender", "google_form_fill"])
async def test_no_safe_mode_types_refused(anon_client, test_engine, alice, job_type):
    resp = await anon_client.post("/api/jobs", headers=alice["h"], json={
        "name": "x", "job_type": job_type, "payload": {}})
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "not_available_over_api"
    jid = _job(test_engine, alice["id"], job_type, {})
    resp = await anon_client.post(f"/api/jobs/{jid}/run", headers=alice["h"])
    assert resp.status_code == 403


async def test_pipeline_with_unsafe_step_refused(anon_client, alice):
    resp = await anon_client.post("/api/jobs", headers=alice["h"], json={
        "name": "p", "job_type": "pipeline", "payload": {"steps": [
            {"job_type": "hacker_news_digest", "payload": {}},
            {"job_type": "tw104_apply", "payload": {"dry_run": False}}]}})
    assert resp.status_code == 403


async def test_rate_limit(anon_client, test_engine, alice, monkeypatch):
    monkeypatch.setenv("API_RUN_RATE_LIMIT", "2/h")
    jid = _job(test_engine, alice["id"], "hacker_news_digest", {})
    for _ in range(2):
        assert (await anon_client.post(f"/api/jobs/{jid}/run", headers=alice["h"])).status_code == 202
    resp = await anon_client.post(f"/api/jobs/{jid}/run", headers=alice["h"])
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0


async def test_schema_and_summary_expose_side_effects(anon_client, test_engine, alice):
    body = (await anon_client.get("/api/automations/greenhouse_apply/schema",
                                  headers=alice["h"])).json()
    assert body["side_effects"] == "external" and body["safe_overrides"] == {"dry_run": True}
    jid = _job(test_engine, alice["id"], "greenhouse_apply", {**GH, "dry_run": True})
    run_id = (await anon_client.post(f"/api/jobs/{jid}/run", headers=alice["h"])).json()["run_id"]
    summary = (await anon_client.get(f"/api/runs/{run_id}/summary", headers=alice["h"])).json()
    assert summary["safe_mode"] is True


# ── run:external — the owner's explicit grant of real submits to one token ───

async def test_token_with_run_external_may_create_and_trigger_a_real_submit(
        anon_client, test_engine, alice):
    with Session(test_engine) as s:
        _, plain = api_tokens.create(s, s.get(User, alice["id"]), "submit",
                                     "read,run,run:external")
    granted = {"Authorization": f"Bearer {plain}"}
    resp = await anon_client.post("/api/jobs", headers=granted, json={
        "name": "gh", "job_type": "greenhouse_apply", "payload": {**GH, "dry_run": False}})
    assert resp.status_code == 201, resp.text
    resp = await anon_client.post(f"/api/jobs/{resp.json()['id']}/run", headers=granted)
    assert resp.status_code == 202
    assert len(_runs(test_engine)) == 1
    # the grant is per token: the same user's ordinary token is still refused
    resp = await anon_client.post("/api/jobs", headers=alice["h"], json={
        "name": "gh2", "job_type": "greenhouse_apply", "payload": {**GH, "dry_run": False}})
    assert resp.status_code == 403
