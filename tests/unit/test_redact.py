"""Session credentials never reach a run's log, its stored result or a trace."""
import json
from unittest.mock import patch

import pytest

from src.automation.redact import MASK, redact

# The shape of the Playwright error that leaked a session on 2026-12-29 (values made up).
PLAYWRIGHT_ERROR = (
    "APIRequestContext.get: read ECONNRESET\nCall log:\n"
    "  - → GET https://www.linkedin.com/voyager/api/jobs/jobPostings/1\n"
    "    - accept: application/json\n"
    "    - csrf-token: ajax:12345678901\n"
    '    - cookie: bcookie="v=2&aaa"; li_at=FAKE-SECRET-VALUE; JSESSIONID=ajax:12345678901\n')
SECRETS = ("FAKE-SECRET-VALUE", "12345678901", "v=2&aaa")


def test_playwright_call_log_keeps_the_cause_and_loses_the_credentials():
    out = redact(PLAYWRIGHT_ERROR + "); keeping job (fail-open)")
    assert not any(s in out for s in SECRETS)
    assert "read ECONNRESET" in out and "accept: application/json" in out
    assert out.endswith("keeping job (fail-open)")


def test_credentials_are_masked_after_the_line_breaks_are_lost():
    out = redact(" ".join(PLAYWRIGHT_ERROR.split()))
    assert "FAKE-SECRET-VALUE" not in out


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abcdefghijklmnop1234", "sent Bearer abcdefghijklmnop1234 to it",
    "set-cookie: sid=abcdefghijklmnop1234; Path=/"])
def test_tokens_and_cookies_are_masked(text):
    assert "abcdefghijklmnop1234" not in redact(text) and MASK in redact(text)


def test_nested_results_are_masked_and_other_values_kept():
    out = redact({"warnings": [PLAYWRIGHT_ERROR], "n": 3, "ok": True, "x": None})
    assert not any(s in json.dumps(out) for s in SECRETS)
    assert (out["n"], out["ok"], out["x"]) == (3, True, None)


@pytest.mark.parametrize("text", [
    "Do you accept our cookie policy: yes or no?", "Session 3 of the interview",
    "https://jobs.example.com/apply?session_type=remote&token=1"])
def test_ordinary_text_is_untouched(text):
    assert redact(text) == text


def _run(flow_result):
    """Drive one run through the executor; everything it stored or sent, as text."""
    import asyncio

    from src.automation import executor
    seen = []

    async def flow(*_a, **_k):
        if isinstance(flow_result, Exception):
            raise flow_result
        return flow_result, {}, {"served_model": "m", "fallback_used": False, "models_attempted": 1}

    def judge(_job_type, result, *_a):
        seen.append(result)
        from types import SimpleNamespace
        return SimpleNamespace(score=1, confidence=1, notes="", method="t", judge_model="")

    with patch.object(executor, "_run_flow", flow), \
         patch.object(executor, "evaluate", judge), \
         patch.object(executor, "append_log", lambda _i, m: seen.append(m)), \
         patch.object(executor, "_update_run", lambda *a, **k: seen.append((a, k))), \
         patch.object(executor.spec, "run_result_hook", lambda *a: seen.append(a)), \
         patch.object(executor.reflection, "record_run", lambda *a: seen.append(a)), \
         patch.object(executor.langfuse_tracer, "record_run", lambda **k: seen.append(k)):
        asyncio.run(executor.execute_run(1, "linkedin_apply", {"max_retries": 0}))
    assert any(isinstance(s, dict) and "duration_secs" in s for s in seen), "no trace was sent"
    return repr(seen)


@pytest.mark.parametrize("outcome", [
    {"summary": "s", "applied": [], "skipped": [], "warnings": [PLAYWRIGHT_ERROR]},
    RuntimeError(PLAYWRIGHT_ERROR)], ids=["result", "exception"])
def test_the_executor_masks_everything_it_stores_or_sends(outcome):
    assert not any(s in _run(outcome) for s in SECRETS)


def test_append_log_masks_the_message():
    from src.automation import progress
    sent = []

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def execute(self, _sql, params): sent.append(params["entry"])
        def commit(self): pass

    class Engine:
        def connect(self): return Conn()

    with patch("src.database.get_engine", lambda: Engine()):
        progress.append_log(1, PLAYWRIGHT_ERROR)
    assert sent and not any(s in sent[0] for s in SECRETS)
