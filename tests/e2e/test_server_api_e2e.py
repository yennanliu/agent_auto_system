"""End-to-end: the real server over real HTTP — run stats, bulk delete, SSE stream.

Hermetic. The app runs under uvicorn in a subprocess against a temp SQLite file
(scheduler, canaries and browser login off). Job/Run rows are seeded straight into
that file, so nothing calls an LLM or the network. Covers the single-scan
``GET /api/stats`` aggregate, the set-based ``DELETE /api/runs`` and the
change-gated, off-event-loop SSE poll in ``GET /api/runs/{id}/stream``.

    uv run pytest tests/e2e/test_server_api_e2e.py -v -m e2e
"""
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, create_engine, delete, select

from src.models import Job, Run

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
ADMIN = ("e2e_admin", "e2e-admin-pass")
USER = ("e2e_user", "e2e-user-pass")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("e2e_db") / "auto.db"
    port = _free_port()
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db_file}",
        "SCHEDULER_ENABLED": "0",
        "CANARY_ENABLED": "0",
        "BROWSER_LOGIN_ENABLED": "0",
        "AUTOMATION_PLUGINS_ENABLED": "0",
        "OTEL_ENABLED": "false",
        "CREWAI_DISABLE_TELEMETRY": "true",
        "APP_SECRET": "e2e-secret",
        "ADMIN_USERNAME": ADMIN[0],
        "ADMIN_PASSWORD": ADMIN[1],
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.main:app", "--port", str(port), "--log-level", "warning"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            if proc.poll() is not None:
                err = proc.stderr.read().decode(errors="replace")[-2000:] if proc.stderr else ""
                pytest.skip(f"uvicorn exited early: {err}")
            try:
                if httpx.get(f"{base}/api/auth/me", timeout=1).status_code in (200, 401):
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                pytest.skip("uvicorn did not start within 60s")
            time.sleep(0.3)

        engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        with _login(base, *ADMIN) as admin:
            resp = admin.post("/api/admin/users", json={
                "username": USER[0], "password": USER[1], "allowed_automations": ["*"],
            })
            assert resp.status_code == 201, resp.text
            user_id = resp.json()["id"]
            admin_id = admin.get("/api/auth/me").json()["id"]
        yield {"base": base, "engine": engine, "admin_id": admin_id, "user_id": user_id}
        engine.dispose()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def _login(base: str, username: str, password: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=base, timeout=15) as c:
        resp = c.post("/api/auth/login", json={"username": username, "password": password})
        assert resp.status_code == 200, resp.text
        yield c


@pytest.fixture
def db(server):
    """A clean run/job table per test."""
    with Session(server["engine"]) as s:
        s.exec(delete(Run))
        s.exec(delete(Job))
        s.commit()
        yield s


def _job(s: Session, owner: int) -> Job:
    job = Job(name="e2e", job_type="hn_digest", payload="{}", created_by=owner)
    s.add(job)
    s.commit()
    s.refresh(job)
    return job


def _run(s: Session, job: Job, user_id: int, status: str = "success", **kw) -> Run:
    started = datetime.now(UTC) - timedelta(seconds=30)
    finished = started + timedelta(seconds=10) if status in ("success", "failed") else None
    run = Run(job_id=job.id, user_id=user_id, status=status,
              started_at=started, finished_at=finished, **kw)
    s.add(run)
    s.commit()
    s.refresh(run)
    return run


# ── GET /api/stats ──────────────────────────────────────────────────────

def _seed_stats(s: Session, admin_id: int, user_id: int):
    aj, uj = _job(s, admin_id), _job(s, user_id)
    # Admin-owned runs
    _run(s, aj, admin_id, "success", llm_provider="openai", llm_model="gpt-b",
         tokens_in=100, tokens_out=50, cost_usd=0.5, eval_score=80, eval_confidence=0.8,
         eval_method="llm", retry_count=1, fallback_used=True, validation_passed=True)
    _run(s, aj, admin_id, "failed", llm_provider="openai", llm_model="gpt-a",
         tokens_in=10, tokens_out=5, cost_usd=0.1, eval_score=40, eval_confidence=0.5,
         eval_method="llm", eval_notes="self-graded fallback", validation_passed=False)
    _run(s, aj, admin_id, "running", llm_provider="gemini", llm_model="flash")
    # User-owned runs
    _run(s, uj, user_id, "success", llm_provider="openai", llm_model="gpt-a",
         tokens_in=7, tokens_out=3, cost_usd=0.2, eval_score=60, eval_confidence=0.6,
         eval_method="heuristic", validation_passed=True)
    _run(s, uj, user_id, "queued")


def test_stats_admin_sees_everything(server, db):
    _seed_stats(db, server["admin_id"], server["user_id"])
    with _login(server["base"], *ADMIN) as c:
        st = c.get("/api/stats").json()

    assert st["total_runs"] == 5
    assert (st["failed"], st["active"]) == (1, 2)
    assert st["total_tokens_in"] == 117 and st["total_tokens_out"] == 58
    assert st["total_cost_usd"] == pytest.approx(0.8)
    assert st["avg_eval_score"] == pytest.approx(60.0)
    # Eval trust: 3 scored, 2 by an LLM judge, 1 heuristic, 1 independent (one is self-graded)
    assert (st["eval_scored"], st["eval_llm"], st["eval_heuristic"], st["eval_independent"]) == (3, 2, 1, 1)
    assert st["retried_runs"] == 1 and st["avg_retries"] == pytest.approx(0.2)
    assert st["fallback_runs"] == 1
    assert (st["validated_runs"], st["validation_fails"]) == (3, 1)
    # Provider model lists are derived from the per-model breakdown, sorted
    assert st["by_provider"]["openai"]["models"] == ["gpt-a", "gpt-b"]
    assert st["by_provider"]["gemini"]["models"] == ["flash"]
    assert st["by_provider"]["openai"]["runs"] == 3
    assert {m["model"] for m in st["by_model"]["openai"]} == {"gpt-a", "gpt-b"}


def test_stats_success_count_not_clobbered_by_per_model_rows(server, db):
    """Regression: the per-model loop used to rebind `n_success`, so the top-level
    success/success_rate reported the last model row's count."""
    _seed_stats(db, server["admin_id"], server["user_id"])
    with _login(server["base"], *ADMIN) as c:
        st = c.get("/api/stats").json()
    assert st["success"] == 2
    assert st["success_rate"] == pytest.approx(66.7)


def test_stats_non_admin_scoped_to_own_runs(server, db):
    _seed_stats(db, server["admin_id"], server["user_id"])
    with _login(server["base"], *USER) as c:
        st = c.get("/api/stats").json()

    assert st["total_runs"] == 2
    assert (st["success"], st["failed"], st["active"]) == (1, 0, 1)
    assert (st["eval_scored"], st["eval_llm"], st["eval_heuristic"]) == (1, 0, 1)
    assert st["fallback_runs"] == 0
    assert (st["validated_runs"], st["validation_fails"]) == (1, 0)
    assert set(st["by_provider"]) == {"openai", "unknown"}
    assert st["by_provider"]["openai"]["models"] == ["gpt-a"]
    assert st["by_provider"]["unknown"]["models"] == []


def test_stats_empty(server, db):
    with _login(server["base"], *ADMIN) as c:
        st = c.get("/api/stats").json()
    assert st["total_runs"] == 0


# ── DELETE /api/runs ─────────────────────────────────────────────────────────

def _ids(s: Session) -> set[int]:
    s.expire_all()
    return {r.id for r in s.exec(select(Run)).all()}


def test_delete_by_ids_skips_active_and_foreign(server, db):
    aj, uj = _job(db, server["admin_id"]), _job(db, server["user_id"])
    a_done = _run(db, aj, server["admin_id"], "success")
    u_done = _run(db, uj, server["user_id"], "failed")
    u_active = _run(db, uj, server["user_id"], "running")
    u_queued = _run(db, uj, server["user_id"], "queued")

    ids = ",".join(str(r.id) for r in (a_done, u_done, u_active, u_queued))
    with _login(server["base"], *USER) as c:
        resp = c.delete(f"/api/runs?ids={ids}")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": 1}  # only the user's own finished run
    assert _ids(db) == {a_done.id, u_active.id, u_queued.id}


def test_delete_by_ids_garbage_is_noop(server, db):
    job = _job(db, server["admin_id"])
    r = _run(db, job, server["admin_id"], "success")
    with _login(server["base"], *ADMIN) as c:
        assert c.delete("/api/runs?ids=abc,,").json() == {"deleted": 0}
        assert c.delete("/api/runs").json() == {"deleted": 0}
    assert _ids(db) == {r.id}


def test_delete_all_admin_keeps_active(server, db):
    aj, uj = _job(db, server["admin_id"]), _job(db, server["user_id"])
    _run(db, aj, server["admin_id"], "success")
    _run(db, uj, server["user_id"], "failed")
    pending = _run(db, aj, server["admin_id"], "pending")
    running = _run(db, uj, server["user_id"], "running")
    with _login(server["base"], *ADMIN) as c:
        assert c.delete("/api/runs?delete_all=true").json() == {"deleted": 2}
    assert _ids(db) == {pending.id, running.id}


def test_delete_all_non_admin_only_own(server, db):
    aj, uj = _job(db, server["admin_id"]), _job(db, server["user_id"])
    a1 = _run(db, aj, server["admin_id"], "success")
    _run(db, uj, server["user_id"], "success")
    _run(db, uj, server["user_id"], "failed")
    with _login(server["base"], *USER) as c:
        assert c.delete("/api/runs?delete_all=true").json() == {"deleted": 2}
    assert _ids(db) == {a1.id}


# ── GET /api/runs/{id}/stream (SSE) ──────────────────────────────────────────

def _set(engine, run_id: int, **fields):
    with Session(engine) as s:
        run = s.get(Run, run_id)
        for k, v in fields.items():
            setattr(run, k, v)
        s.add(run)
        s.commit()


def _entry(msg: str) -> dict:
    return {"ts": datetime.now(UTC).isoformat(), "msg": msg}


def test_stream_sends_only_new_entries_until_terminal(server, db):
    job = _job(db, server["admin_id"])
    e1, e2, e3 = _entry("step one"), _entry("step two"), _entry("done")
    run = _run(db, job, server["admin_id"], "running", log=json.dumps([e1]))
    engine = server["engine"]

    events: list[dict] = []
    with _login(server["base"], *ADMIN) as c, \
            c.stream("GET", f"/api/runs/{run.id}/stream", timeout=20) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            events.append(json.loads(line[len("data: "):]))
            if len(events) == 1:
                _set(engine, run.id, log=json.dumps([e1, e2]))
            elif len(events) == 2:
                _set(engine, run.id, log=json.dumps([e1, e2, e3]), status="success",
                     result=json.dumps({"summary": "ok", "items": [1, 2]}),
                     finished_at=datetime.now(UTC))
        # Loop exits only because the server closed the stream on a terminal status.

    assert len(events) == 3, events
    assert events[0]["status"] == "running" and events[0]["new_logs"] == [e1]
    assert events[1]["status"] == "running" and events[1]["new_logs"] == [e2]
    assert events[2]["status"] == "success" and events[2]["new_logs"] == [e3]
    assert events[2]["result"] == {"summary": "ok", "items": [1, 2]}


def test_stream_status_change_without_new_logs(server, db):
    job = _job(db, server["admin_id"])
    run = _run(db, job, server["admin_id"], "queued", log=json.dumps([_entry("queued")]))

    events: list[dict] = []
    with _login(server["base"], *ADMIN) as c, \
            c.stream("GET", f"/api/runs/{run.id}/stream", timeout=20) as resp:
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            events.append(json.loads(line[len("data: "):]))
            if len(events) == 1:
                # Same log, new status: still emits, with no new_logs key.
                _set(server["engine"], run.id, status="failed", result="not json")

    assert [e["status"] for e in events] == ["queued", "failed"]
    assert "new_logs" not in events[1]
    assert events[1]["result"] == "not json"  # unparseable result passes through raw


def test_stream_foreign_run_is_404(server, db):
    job = _job(db, server["admin_id"])
    run = _run(db, job, server["admin_id"], "running")
    with _login(server["base"], *USER) as c:
        assert c.get(f"/api/runs/{run.id}/stream").status_code == 404
