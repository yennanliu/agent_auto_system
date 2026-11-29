"""Pins the behaviour of the core/router simplifications (PR #151).

Covers: executor terminal bookkeeping (one branch for success + failure),
``concurrency.gates_for`` reading the config once, ``flow_steps.step_states``,
the concurrent GitHub SSO fetch, and both ``_public()`` user serialisers
sharing ``auth.user_allowed_automations``.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from src.automation import concurrency, flow_steps
from src.models import Job, Run

# ── executor: one terminal branch for success and failure ─────────────────────

_SERVE = {"served_model": "test/model", "models_attempted": 1, "fallback_used": False}


@pytest.fixture
def seeded_run(test_engine):
    with Session(test_engine) as s:
        job = Job(name="t", job_type="hacker_news_digest", payload="{}")
        s.add(job)
        s.commit()
        s.refresh(job)
        run = Run(job_id=job.id, status="pending")
        s.add(run)
        s.commit()
        s.refresh(run)
        return run.id


@pytest.fixture
def executor_spies(test_engine, mocker):
    mocker.patch("src.automation.executor.get_engine", return_value=test_engine)
    logs: list[str] = []
    mocker.patch("src.automation.executor.append_log", side_effect=lambda _id, m: logs.append(m))
    record = mocker.patch("src.automation.executor._record_run")
    trace = mocker.patch("src.automation.executor.langfuse_tracer.record_run", return_value=None)
    return SimpleNamespace(logs=logs, record=record, trace=trace)


@pytest.mark.parametrize(
    ("result", "status", "log_line"),
    [
        ({"digest": "Top HN stories today about AI and Rust", "stories": [1, 2, 3]},
         "success", "Automation completed successfully!"),
        ({"error": "boom"}, "failed", "Automation reported failure: boom"),
    ],
)
async def test_terminal_status_is_recorded_once_everywhere(
    test_engine, seeded_run, executor_spies, mocker, result, status, log_line,
):
    mocker.patch("src.automation.executor._run_flow",
                 new=AsyncMock(return_value=(result, {"prompt_tokens": 3, "completion_tokens": 4}, _SERVE)))

    from src.automation.executor import execute_run
    await execute_run(seeded_run, "hacker_news_digest", {"max_retries": 0})

    with Session(test_engine) as s:
        run = s.get(Run, seeded_run)
    assert run.status == status
    assert run.validation_passed is (status == "success")
    assert json.loads(run.result) == result
    assert log_line in executor_spies.logs
    # telemetry + trace both see the same status as the DB row, exactly once
    executor_spies.record.assert_called_once()
    assert executor_spies.record.call_args.kwargs["status"] == status
    assert executor_spies.record.call_args.kwargs["tokens_in"] == 3
    executor_spies.trace.assert_called_once()
    assert executor_spies.trace.call_args.kwargs["status"] == status


async def test_success_log_still_matches_done_step_marker(test_engine, seeded_run, executor_spies, mocker):
    """The step graph's Done step triggers on 'completed successfully'."""
    mocker.patch("src.automation.executor._run_flow", new=AsyncMock(return_value=(
        {"digest": "Top HN stories today about AI and Rust", "stories": [1]}, {}, _SERVE)))
    from src.automation.executor import execute_run
    await execute_run(seeded_run, "hacker_news_digest", {"max_retries": 0})

    entries = [{"msg": m} for m in executor_spies.logs]
    states = flow_steps.step_states("hacker_news_digest", entries, "success")
    assert states[-1]["name"] == "Done"
    assert all(s["status"] == "done" for s in states), states


async def test_run_flow_reraises_the_last_retriable_error(mocker):
    """With last_exc gone, exhausting retries must still surface the provider
    error itself — never the 'unreachable' AssertionError."""
    import sys
    import types

    from src.automation import executor
    from src.automation.harness.provider import MAX_LLM_ATTEMPTS

    mocker.patch("src.automation.executor.append_log")
    mocker.patch("src.automation.executor.asyncio.sleep", new=AsyncMock())
    calls = {"n": 0}

    class FakeFlow:
        state = SimpleNamespace(usage={})

        def kickoff(self, inputs=None):
            calls["n"] += 1
            raise RuntimeError(f"503 unavailable #{calls['n']}")

    mod = types.ModuleType("fake_flow_mod_simplify")
    mod.FakeFlow = FakeFlow
    mocker.patch.dict(sys.modules, {"fake_flow_mod_simplify": mod})
    mocker.patch.dict(executor._FLOW_MAP, {"__t__": ("fake_flow_mod_simplify", "FakeFlow", "log")})

    with pytest.raises(RuntimeError, match=f"#{MAX_LLM_ATTEMPTS}$"):
        await executor._run_flow(0, "__t__", {}, "gemini", "gemini/gemini-2.5-flash")
    assert calls["n"] == MAX_LLM_ATTEMPTS


# ── concurrency.gates_for: one config read, consistent limits ─────────────────

_CONC_ENV = (
    "MAX_CONCURRENT_BROWSER_RUNS", "MAX_CONCURRENT_LLM_RUNS",
    "MAX_CONCURRENT_BROWSER_RUNS_PER_TYPE", "MAX_CONCURRENT_LLM_RUNS_PER_TYPE",
    "MAX_CONCURRENT_RUNS_LINKEDIN_APPLY", "MAX_CONCURRENT_RUNS_HACKER_NEWS_DIGEST",
)


@pytest.fixture
def conc_cfg(tmp_path, monkeypatch):
    for var in _CONC_ENV:
        monkeypatch.delenv(var, raising=False)
    path = tmp_path / "concurrency.yaml"
    path.write_text(
        "global: {browser: 3, llm: 5}\n"
        "per_type_default: {browser: 2, llm: 4}\n"
        "per_type: {linkedin_apply: 1}\n"
    )
    monkeypatch.setenv("CONCURRENCY_CONFIG", str(path))
    return path


async def test_gates_for_reads_config_once(conc_cfg, mocker):
    spy = mocker.spy(concurrency, "load_config")
    gates = concurrency.gates_for("linkedin_apply")
    assert spy.call_count == 1
    assert len(gates) == 2


async def test_gates_for_limits_and_messages(conc_cfg):
    (type_sem, type_msg), (class_sem, class_msg) = concurrency.gates_for("linkedin_apply")
    assert type_sem._value == 1
    assert class_sem._value == 3
    assert type_msg == "waiting for a free slot in the linkedin_apply queue (limit 1)"
    assert class_msg == "waiting for a free browser slot (global limit 3)"

    (llm_type, llm_type_msg), (llm_class, llm_class_msg) = concurrency.gates_for("hacker_news_digest")
    assert llm_type._value == 4 and llm_class._value == 5
    assert "(limit 4)" in llm_type_msg and "global limit 5" in llm_class_msg


async def test_gates_for_reuses_semaphores_per_queue_and_class(conc_cfg):
    a_type, a_class = (g[0] for g in concurrency.gates_for("linkedin_apply"))
    b_type, b_class = (g[0] for g in concurrency.gates_for("linkedin_apply"))
    c_type, c_class = (g[0] for g in concurrency.gates_for("tw104_apply"))
    assert a_type is b_type and a_class is b_class      # same queue → same semaphore
    assert c_type is not a_type                          # own queue per automation
    assert c_class is a_class                            # shared browser ceiling


async def test_gates_for_env_override_beats_file(conc_cfg, monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_RUNS_HACKER_NEWS_DIGEST", "7")
    (sem, msg), _ = concurrency.gates_for("hacker_news_digest")
    assert sem._value == 7 and "(limit 7)" in msg


def test_semaphore_wrappers_were_removed():
    assert not hasattr(concurrency, "semaphore_for")
    assert not hasattr(concurrency, "type_semaphore_for")


# ── flow_steps.step_states ────────────────────────────────────────────────────

def test_step_states_non_pipeline_matches_infer():
    logs = [{"msg": "Validating result..."}]
    assert flow_steps.step_states("hacker_news_digest", logs, "running") == \
        flow_steps.infer_step_states("hacker_news_digest", logs, "running")


def test_step_states_pipeline_uses_step_markers():
    logs = [{"msg": "[Step 1/2] hacker_news_digest"}, {"msg": "[Step 2/2] web_scraper"}]
    assert flow_steps.step_states("pipeline", logs, "running") == \
        flow_steps.pipeline_step_states(logs, "running")


@pytest.mark.parametrize("job_type,logs", [
    ("hacker_news_digest", [{"msg": "Validating result..."}, {"msg": "Evaluation complete"}]),
    ("pipeline", [{"msg": "[Step 1/2] a"}, {"msg": "x"}, {"msg": "[Step 2/2] b"}]),
])
def test_run_step_logs_states_agree_with_step_states(job_type, logs):
    """The overview grid and the per-step log view must never drift apart."""
    view = flow_steps.run_step_logs(job_type, logs, "running")
    states = flow_steps.step_states(job_type, logs, "running")
    assert [{"name": v["name"], "status": v["status"]} for v in view] == \
        [{"name": s["name"], "status": s["status"]} for s in states]
    assert sum(len(v["logs"]) for v in view) == len(logs)


def test_run_step_logs_unknown_type_is_empty():
    assert flow_steps.run_step_logs("no_such_type", [{"msg": "x"}], "running") == []


def test_jobs_router_grid_uses_step_states(mocker):
    from src.routers import jobs
    spy = mocker.patch("src.routers.jobs.step_states", return_value=[{"name": "A", "status": "success"}])
    run = Run(job_id=1, status="success", log=json.dumps([{"msg": "hi"}]))
    assert jobs._run_step_states("pipeline", run) == [{"name": "A", "status": "success"}]
    spy.assert_called_once_with("pipeline", [{"msg": "hi"}], "success")


# ── GitHub SSO: user + emails fetched concurrently ────────────────────────────

class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _GitHubClient:
    """Fake Authlib client. Each GET waits until *both* requests are in flight,
    so a sequential implementation would deadlock (and time out the test)."""

    def __init__(self, user=None, emails=None, user_exc=None, emails_exc=None):
        self.user, self.emails = user, emails
        self.user_exc, self.emails_exc = user_exc, emails_exc
        self.in_flight = 0
        self.both = asyncio.Event()

    async def get(self, path, token=None):
        self.in_flight += 1
        if self.in_flight == 2:
            self.both.set()
        await self.both.wait()
        if path == "user":
            if self.user_exc:
                raise self.user_exc
            return _Resp(self.user)
        if self.emails_exc:
            raise self.emails_exc
        return _Resp(self.emails)


async def _identity(client):
    from src.routers.oauth import _identity
    return await asyncio.wait_for(_identity("github", client, {"access_token": "t"}), timeout=2)


async def test_github_identity_fetches_concurrently_and_prefers_primary_verified():
    client = _GitHubClient(
        user={"id": 42, "email": "public@x.io", "name": None, "login": "octo"},
        emails=[{"email": "other@x.io", "primary": False, "verified": True},
                {"email": "main@x.io", "primary": True, "verified": True}],
    )
    ident = await _identity(client)
    assert ident == {"sub": "42", "email": "main@x.io", "email_verified": True, "name": "octo"}


async def test_github_identity_emails_failure_falls_back_to_profile():
    client = _GitHubClient(user={"id": 7, "email": "pub@x.io", "name": "N"},
                           emails_exc=RuntimeError("scope missing"))
    ident = await _identity(client)
    assert ident == {"sub": "7", "email": "pub@x.io", "email_verified": False, "name": "N"}


async def test_github_identity_unverified_primary_is_not_trusted():
    client = _GitHubClient(user={"id": 1, "email": None, "login": "l"},
                           emails=[{"email": "p@x.io", "primary": True, "verified": False}])
    ident = await _identity(client)
    assert ident["email"] is None and ident["email_verified"] is False


async def test_github_identity_user_failure_raises():
    client = _GitHubClient(user_exc=RuntimeError("401 bad token"), emails=[])
    with pytest.raises(RuntimeError, match="bad token"):
        await _identity(client)


async def test_unknown_provider_still_404s():
    from src.routers.oauth import _identity
    with pytest.raises(HTTPException) as e:
        await _identity("gitlab", object(), {})
    assert e.value.status_code == 404


# ── _public(): both routers share auth.user_allowed_automations ───────────────

@pytest.mark.parametrize(("stored", "expected"), [
    ("*", "*"),
    (" * ", "*"),
    ('["hacker_news_digest", "web_scraper"]', ["hacker_news_digest", "web_scraper"]),
    ("[]", []),
    ("", []),
    (None, []),
    ("not json", []),
    ('{"a": 1}', []),   # valid JSON but not a list → [] (matches assert_can_run)
    ('"web_scraper"', []),
])
def test_public_allowlist_is_consistent(stored, expected):
    from src.auth import user_allowed_automations
    from src.models import User
    from src.routers import admin, auth

    user = User(id=1, username="u", password_hash="x", is_admin=False,
                is_active=True, allowed_automations=stored)
    assert user_allowed_automations(user) == expected
    assert auth._public(user)["allowed_automations"] == expected
    assert admin._public(user)["allowed_automations"] == expected
    assert "password_hash" not in auth._public(user)
    assert "password_hash" not in admin._public(user)
