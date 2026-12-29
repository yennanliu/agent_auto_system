"""Integration tests for the runs-router efficiency changes (PR #151).

- GET /api/stats: the overall/trust/reliability numbers come from ONE scan
  of `run`, and each provider's model list from the per-model GROUP BY.
- DELETE /api/runs: one set-based DELETE (no row loading), same scoping.
- GET /api/runs/{id}/stream: the log is re-parsed only when it changed, and
  each event still carries only the new entries.
"""
import asyncio
import json
import re
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from src.auth import hash_password
from src.models import Job, Run, User

# ── helpers ───────────────────────────────────────────────────────────────────


def _user(engine, name, *, admin=False) -> int:
    with Session(engine) as s:
        u = User(username=name, password_hash=hash_password("password123"),
                 is_admin=admin, is_active=True, allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        return u.id


def _job(engine) -> int:
    with Session(engine) as s:
        j = Job(name="j", job_type="web_scraper", payload=json.dumps({"url": "https://x"}))
        s.add(j)
        s.commit()
        s.refresh(j)
        return j.id


def _run(engine, job_id, **kw) -> int:
    kw.setdefault("status", "success")
    with Session(engine) as s:
        r = Run(job_id=job_id, **kw)
        s.add(r)
        s.commit()
        s.refresh(r)
        return r.id


async def _login(client, name):
    resp = await client.post("/api/auth/login", json={"username": name, "password": "password123"})
    assert resp.status_code == 200, resp.text


@contextmanager
def _capture_sql(engine):
    stmts: list[str] = []

    def _before(conn, cursor, statement, params, context, executemany):
        stmts.append(re.sub(r"\s+", " ", statement).strip())

    event.listen(engine, "before_cursor_execute", _before)
    try:
        yield stmts
    finally:
        event.remove(engine, "before_cursor_execute", _before)


def _seed_mixed(engine, job_id, user_id=None):
    """A spread of runs touching every counter the merged aggregate computes."""
    rows = [
        dict(status="success", llm_provider="gemini", llm_model="gemini/b", tokens_in=10, tokens_out=5,
             cost_usd=0.01, eval_score=80, eval_confidence=0.8, eval_method="llm",
             retry_count=0, fallback_used=False, validation_passed=True),
        dict(status="success", llm_provider="gemini", llm_model="gemini/a", tokens_in=20, tokens_out=10,
             cost_usd=0.02, eval_score=60, eval_confidence=0.6, eval_method="llm",
             eval_notes="self-graded (no independent judge)", retry_count=2,
             fallback_used=True, validation_passed=True),
        dict(status="failed", llm_provider="openai", llm_model="openai/gpt", tokens_in=5, tokens_out=0,
             cost_usd=0.005, eval_score=10, eval_confidence=0.3, eval_method="heuristic",
             retry_count=1, fallback_used=False, validation_passed=False),
        dict(status="running", llm_provider=None, llm_model=None),
        dict(status="queued"),
        dict(status="success", llm_provider="gemini", llm_model="gemini/b", tokens_in=1, tokens_out=1,
             cost_usd=0.0, validation_passed=None),
    ]
    for r in rows:
        _run(engine, job_id, user_id=user_id, **r)
    return rows


# ── stats ─────────────────────────────────────────────────────────────────────

async def test_stats_merged_aggregate_values(client, test_engine):
    job = _job(test_engine)
    _seed_mixed(test_engine, job)

    data = (await client.get("/api/stats")).json()
    assert data["total_runs"] == 6
    assert (data["success"], data["failed"], data["active"]) == (3, 1, 2)
    assert data["total_tokens_in"] == 36 and data["total_tokens_out"] == 16
    assert data["total_cost_usd"] == pytest.approx(0.035)
    assert data["avg_eval_score"] == pytest.approx(50.0)
    assert data["avg_eval_confidence"] == pytest.approx(round((0.8 + 0.6 + 0.3) / 3, 2))
    # eval trust
    assert data["eval_scored"] == 3
    assert data["eval_llm"] == 2
    assert data["eval_heuristic"] == 1
    assert data["eval_independent"] == 1          # the self-graded one doesn't count
    # retry + fallback + validation gate
    assert data["retried_runs"] == 2
    assert data["avg_retries"] == pytest.approx(0.5)
    assert data["fallback_runs"] == 1
    assert data["validated_runs"] == 3          # True, True, False (None = not gated)
    assert data["validation_fails"] == 1
    assert data["validation_pass_rate"] == pytest.approx(66.7)


async def test_stats_provider_models_derived_from_group_by(client, test_engine):
    job = _job(test_engine)
    _seed_mixed(test_engine, job)

    data = (await client.get("/api/stats")).json()
    assert data["by_provider"]["gemini"]["models"] == ["gemini/a", "gemini/b"]   # distinct + sorted
    assert data["by_provider"]["openai"]["models"] == ["openai/gpt"]
    # every model listed under a provider has a matching by_model row
    for prov, bp in data["by_provider"].items():
        assert sorted(m["model"] for m in data["by_model"].get(prov, [])) == bp["models"]


async def test_stats_scans_run_table_once_for_aggregates(client, test_engine):
    job = _job(test_engine)
    _seed_mixed(test_engine, job)

    with _capture_sql(test_engine) as stmts:
        resp = await client.get("/api/stats")
    assert resp.status_code == 200
    whole_table = [s for s in stmts
                   if re.search(r"FROM run WHERE 1=1", s) and "GROUP BY" not in s]
    assert len(whole_table) == 1, whole_table   # was 4 separate scans
    assert not any("SELECT DISTINCT" in s for s in stmts)


async def test_stats_empty_db_short_circuits(client, test_engine):
    with _capture_sql(test_engine) as stmts:
        data = (await client.get("/api/stats")).json()
    assert data["total_runs"] == 0 and data["by_provider"] == {}
    assert len([s for s in stmts if "FROM run" in s]) == 1


async def test_stats_non_admin_sees_only_own_runs(anon_client, test_engine):
    alice = _user(test_engine, "alice")
    bob = _user(test_engine, "bob")
    job = _job(test_engine)
    _seed_mixed(test_engine, job, user_id=alice)
    _run(test_engine, job, user_id=bob, status="failed", llm_provider="anthropic",
         llm_model="anthropic/x", eval_score=1, eval_method="llm", fallback_used=True)

    await _login(anon_client, "bob")
    data = (await anon_client.get("/api/stats")).json()
    assert data["total_runs"] == 1
    assert (data["success"], data["failed"]) == (0, 1)
    assert data["fallback_runs"] == 1 and data["eval_llm"] == 1
    assert list(data["by_provider"]) == ["anthropic"]
    assert data["by_provider"]["anthropic"]["models"] == ["anthropic/x"]


# ── bulk delete ───────────────────────────────────────────────────────────────

async def test_delete_all_is_one_statement_and_keeps_active(client, test_engine):
    job = _job(test_engine)
    for st in ("success", "failed", "success", "pending", "queued", "running"):
        _run(test_engine, job, status=st, log=json.dumps([{"msg": "x" * 1000}]),
             result=json.dumps({"big": "y" * 1000}))

    with _capture_sql(test_engine) as stmts:
        resp = await client.delete("/api/runs?delete_all=true")
    assert resp.json() == {"deleted": 3}

    run_stmts = [s for s in stmts if re.search(r"\brun\b", s) and "user" not in s.split(" FROM ")[-1][:6]]
    assert sum(s.startswith("DELETE FROM run") for s in run_stmts) == 1
    assert not any(s.startswith("SELECT") and "run.log" in s for s in run_stmts)   # no blob loading

    with Session(test_engine) as s:
        left = sorted(r.status for r in s.exec(select(Run)).all())
    assert left == ["pending", "queued", "running"]


async def test_delete_by_ids_ignores_garbage_and_active(client, test_engine):
    job = _job(test_engine)
    a = _run(test_engine, job, status="success")
    b = _run(test_engine, job, status="running")
    c = _run(test_engine, job, status="failed")

    resp = await client.delete(f"/api/runs?ids={a},{b},abc,,{c},99999")
    assert resp.json() == {"deleted": 2}
    with Session(test_engine) as s:
        assert [r.id for r in s.exec(select(Run)).all()] == [b]


async def test_non_admin_delete_only_touches_own_runs(anon_client, test_engine):
    alice = _user(test_engine, "alice")
    bob = _user(test_engine, "bob")
    job = _job(test_engine)
    ra = _run(test_engine, job, user_id=alice)
    rb1 = _run(test_engine, job, user_id=bob)
    rb2 = _run(test_engine, job, user_id=bob, status="failed")

    await _login(anon_client, "bob")
    assert (await anon_client.delete(f"/api/runs?ids={ra},{rb1}")).json() == {"deleted": 1}
    assert (await anon_client.delete("/api/runs?delete_all=true")).json() == {"deleted": 1}
    with Session(test_engine) as s:
        assert [r.id for r in s.exec(select(Run)).all()] == [ra]
    assert rb2  # deleted by delete_all


# ── SSE stream ────────────────────────────────────────────────────────────────

def _events(body: bytes) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in body.decode().splitlines()
            if line.startswith("data: ")]


async def test_stream_sends_only_new_entries_and_reparses_on_change(client, test_engine, mocker):
    job = _job(test_engine)
    rid = _run(test_engine, job, status="running", log=json.dumps([{"msg": "one"}]))

    # Drive the run forward from the stream's own poll sleeps: each 0.5 s poll
    # applies the next scripted DB change (None = nothing changed this tick).
    script = [
        None,
        None,
        ("running", [{"msg": "one"}, {"msg": "two"}], None),
        None,
        ("running", [{"msg": "one"}, {"msg": "two"}, {"msg": "three"}], None),
        ("success", [{"msg": "one"}, {"msg": "two"}, {"msg": "three"}], {"answer": 42}),
    ]
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *a, **kw):
        if delay == 0.5 and script:
            step = script.pop(0)
            if step:
                status, log, result = step
                with Session(test_engine) as s:
                    r = s.get(Run, rid)
                    r.status, r.log = status, json.dumps(log)
                    r.result = json.dumps(result) if result is not None else None
                    s.add(r)
                    s.commit()
        await real_sleep(0)

    mocker.patch("src.routers.runs.asyncio.sleep", side_effect=fake_sleep)
    loads = mocker.spy(json, "loads")

    resp = await client.get(f"/api/runs/{rid}/stream")
    events = _events(resp.content)

    assert [e.get("new_logs") for e in events] == [
        [{"msg": "one"}],
        [{"msg": "two"}],
        [{"msg": "three"}],
        None,   # status flip with no new log entries
    ]
    assert events[-1]["status"] == "success"
    assert events[-1]["result"] == {"answer": 42}

    # Each distinct log string was parsed exactly once despite 7 polls.
    log_parses = [c for c in loads.call_args_list
                  if isinstance(c.args[0], str) and c.args[0].startswith('[{"msg"')]
    assert len(log_parses) == 3


async def test_stream_unknown_run_404(client):
    assert (await client.get("/api/runs/424242/stream")).status_code == 404


async def test_stream_tolerates_corrupt_log(client, test_engine):
    job = _job(test_engine)
    rid = _run(test_engine, job, status="failed", log="{not json", result="plain text")
    events = _events((await client.get(f"/api/runs/{rid}/stream")).content)
    assert events == [{"status": "failed", "result": "plain text"}]
