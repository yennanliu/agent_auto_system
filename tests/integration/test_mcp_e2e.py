"""End to end: an MCP client aas ↔ aas-mcp ↔ the real FastAPI app (in process).

The REST layer, auth, validation, side-effect guard and summary are real; only the
flow execution is replaced by a canned result.
"""

import json

import pytest
from httpx import ASGITransport
from mcp.shared.memory import create_connected_server_and_client_session as connect
from sqlmodel import Session

from src import api_tokens, rate_limit
from src.auth import hash_password
from src.mcp_server.client import AasClient
from src.mcp_server.server import build_server
from src.models import Job, Run, User

GH = {"boards": "acme", "first_name": "A", "last_name": "B", "email": "a@example.com"}


@pytest.fixture
async def aas(anon_client, test_engine, mocker):
    """A REST client with alice's token, wired to the app in process; the MCP server
    under test is built on top of it per call."""
    from src.main import app

    async def canned(run_id, job_type, payload):
        from src.automation.executor import _update_run
        result = ({"summary": "1 prepared (dry-run)", "dry_run": payload.get("dry_run"),
                   "jobs_found": 3, "applied": [{"title": "SWE"}],
                   "skipped": [{"title": "PM", "reason": "title"}]}
                  if job_type == "greenhouse_apply" else {"digest": "top stories"})
        _update_run(run_id, "success", result)

    mocker.patch("src.automation.launcher._run_in_background", side_effect=canned)
    mocker.patch("src.automation.executor.get_engine", return_value=test_engine)
    rate_limit.reset()
    with Session(test_engine) as s:
        u = User(username="alice", password_hash=hash_password("password123"),
                 is_active=True, allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        _, plain = api_tokens.create(s, u, "mcp", "read,run")
    client = AasClient("http://test", plain, transport=ASGITransport(app=app))
    client.engine = test_engine
    yield client
    await client.aclose()


async def _call(client, name, **args):
    # One MCP aas per call: anyio task groups can't span a pytest fixture yield.
    async with connect(build_server(client)._mcp_server) as mcp_session:
        res = await mcp_session.call_tool(name, args)
    text = res.content[0].text if res.content else ""
    return res.isError, (res.structuredContent if not res.isError else text)


async def test_list_and_describe(aas):
    err, out = await _call(aas, "list_automations")
    assert not err, out
    by = {a["job_type"]: a for a in out["items"]}
    assert by["greenhouse_apply"]["dry_run_only_over_mcp"] is True
    assert by["email_sender"]["ui_only"] is True
    err, out = await _call(aas, "describe_automation", job_type="hacker_news_digest")
    assert not err and out["schema"]["type"] == "object"


async def test_safe_run_wait_and_read(aas):
    err, out = await _call(aas, "run_automation", job_type="greenhouse_apply",
                           payload={**GH, "dry_run": False})
    assert not err, out
    assert out["safe_mode"] is True and "re-run" in out["next_step"]
    with Session(aas.engine) as s:
        job = s.get(Job, out["job_id"])
        run = s.get(Run, out["run_id"])
        assert json.loads(job.payload)["dry_run"] is True and job.source == "api"
        assert run.trigger == "api"
    err, summary = await _call(aas, "wait_for_run", run_id=out["run_id"], timeout_s=5)
    assert not err and summary["status"] == "success" and summary["timed_out"] is False
    assert summary["safe_mode"] is True
    assert [i["title"] for i in summary["result"]["items"]] == ["SWE", "PM"]
    err, runs = await _call(aas, "list_runs", job_type="greenhouse_apply")
    assert not err and runs["items"][0]["trigger"] == "api"


async def test_no_safe_mode_type_refused(aas):
    err, text = await _call(aas, "run_automation", job_type="email_sender", payload={})
    assert err and "web UI" in text


async def test_real_submit_job_refused_by_rest(aas):
    with Session(aas.engine) as s:
        alice = s.exec(User.__table__.select()).first()
        job = Job(name="real", job_type="greenhouse_apply", created_by=alice.id,
                  payload=json.dumps({**GH, "dry_run": False}))
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id
    err, text = await _call(aas, "run_job", job_id=jid)
    assert err and "dry runs" in text


async def test_bad_payload_reports_schema_errors(aas):
    err, text = await _call(aas, "run_automation", job_type="hacker_news_digest",
                            payload={"bogus": 1})
    assert err and "bogus" in text and "describe_automation" in text


async def test_unknown_and_not_found(aas):
    err, text = await _call(aas, "describe_automation", job_type="nope")
    assert err and "not permitted" in text
    err, text = await _call(aas, "get_run", run_id=999)
    assert err and "not permitted" in text


async def test_cancel_finished_run_conflict(aas):
    _, out = await _call(aas, "run_automation", job_type="hacker_news_digest", payload={})
    await _call(aas, "wait_for_run", run_id=out["run_id"], timeout_s=5)
    err, text = await _call(aas, "cancel_run", run_id=out["run_id"])
    assert err and "not active" in text


async def test_kill_switch(aas, monkeypatch):
    monkeypatch.setenv("API_TOKENS_ENABLED", "0")
    err, text = await _call(aas, "list_runs")
    assert err and "create_api_token.py" in text
