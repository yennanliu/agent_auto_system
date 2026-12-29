"""Schema endpoint, payload validation on create, and the run summary (MCP PR 2)."""

import json

import pytest
from sqlmodel import Session

from src import api_tokens
from src.auth import hash_password
from src.models import Job, Run, User


def _user(engine, name, allowed="*"):
    with Session(engine) as s:
        u = User(username=name, password_hash=hash_password("password123"), is_active=True,
                 allowed_automations=allowed)
        s.add(u)
        s.commit()
        s.refresh(u)
        return u.id


def _bearer(engine, uid):
    with Session(engine) as s:
        _, plain = api_tokens.create(s, s.get(User, uid), "t", "read,run")
    return {"Authorization": f"Bearer {plain}"}


async def test_schema_endpoint(client):
    resp = await client.get("/api/automations/hacker_news_digest/schema")
    assert resp.status_code == 200
    body = resp.json()
    assert body["job_type"] == "hacker_news_digest" and body["custom_ui"] is False
    assert body["schema"]["type"] == "object" and "llm_model" in body["schema"]["properties"]
    assert body["rubric"] and "Done" in body["steps"]


async def test_schema_null_for_bespoke_form(client):
    body = (await client.get("/api/automations/linkedin_apply/schema")).json()
    assert body["custom_ui"] is True and body["schema"] is None


async def test_schema_404_for_unknown_and_disabled(client, mocker):
    assert (await client.get("/api/automations/nope/schema")).status_code == 404
    mocker.patch("src.settings_store.is_automation_enabled", return_value=False)
    assert (await client.get("/api/automations/hacker_news_digest/schema")).status_code == 404


async def test_schema_404_when_not_in_allowlist(anon_client, test_engine):
    uid = _user(test_engine, "limited", allowed='["web_scraper"]')
    h = _bearer(test_engine, uid)
    assert (await anon_client.get("/api/automations/hacker_news_digest/schema",
                                  headers=h)).status_code == 404
    assert (await anon_client.get("/api/automations/web_scraper/schema",
                                  headers=h)).status_code == 200


async def test_token_create_with_bad_payload_is_422(anon_client, test_engine):
    h = _bearer(test_engine, _user(test_engine, "a"))
    resp = await anon_client.post("/api/jobs", headers=h, json={
        "name": "x", "job_type": "hacker_news_digest", "payload": {"bogus": 1}})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "invalid_payload" and "bogus" in detail["errors"][0]["message"]


async def test_token_create_accepts_llm_keys(anon_client, test_engine):
    h = _bearer(test_engine, _user(test_engine, "a"))
    resp = await anon_client.post("/api/jobs", headers=h, json={
        "name": "x", "job_type": "hacker_news_digest",
        "payload": {"llm_provider": "openai", "llm_model": "gpt-4o-mini"}})
    assert resp.status_code == 201, resp.text


async def test_session_create_is_lenient(client):
    resp = await client.post("/api/jobs", json={
        "name": "x", "job_type": "hacker_news_digest", "payload": {"bogus": 1}})
    assert resp.status_code == 201


async def test_run_summary_endpoint(client, test_engine):
    with Session(test_engine) as s:
        job = Job(name="g", job_type="greenhouse_apply", payload="{}", created_by=1)
        s.add(job)
        s.commit()
        s.refresh(job)
        run = Run(job_id=job.id, user_id=1, status="success", validation_passed=True,
                  result=json.dumps({"applied": [{"title": "A"}],
                                     "skipped": [{"title": "S", "reason": "r"}] * 40}))
        s.add(run)
        s.commit()
        s.refresh(run)
        rid = run.id
    resp = await client.get(f"/api/runs/{rid}/summary?items=2&log_tail=0")
    assert resp.status_code == 200
    body = resp.json()
    assert body["quality"]["validation_passed"] is True
    assert [i["title"] for i in body["result"]["items"]] == ["A", "S"]
    assert body["result"]["counts"] == {"applied": 1, "skipped": 40}
    assert (await client.get("/api/runs/99999/summary")).status_code == 404


@pytest.mark.parametrize("query", ["items=51", "log_tail=-1"])
async def test_run_summary_bounds(client, query):
    assert (await client.get(f"/api/runs/1/summary?{query}")).status_code == 422
