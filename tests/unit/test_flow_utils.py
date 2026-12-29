"""extract_usage / tool_failure_messages against crewai's real result types.

Built from crewai's own models (not MagicMocks) so a crewai upgrade that reshapes
CrewOutput fails here instead of silently zeroing token cost.
"""
import asyncio
import contextvars
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from crewai.crews.crew_output import CrewOutput
from crewai.tasks.task_output import TaskOutput
from crewai.tools.tool_failure import ToolFailure, ToolFailureReason, ToolFailureRecord
from crewai.types.usage_metrics import UsageMetrics

from src.automation.cancellation import RunCancelled
from src.automation.flows.utils import (
    UsageMeter,
    extract_usage,
    kickoff_crew,
    tool_failure_messages,
)


def _crew_output(prompt=0, completion=0, failures=()):
    task = TaskOutput(description="d", agent="a", raw="ok", tool_failures=list(failures))
    return CrewOutput(
        raw="ok", tasks_output=[task],
        token_usage=UsageMetrics(prompt_tokens=prompt, completion_tokens=completion),
    )


def _failure(tool, msg):
    return ToolFailureRecord(
        tool_name=tool,
        failure=ToolFailure(message=msg, reason=ToolFailureReason.EXCEPTION),
    )


# ── extract_usage ────────────────────────────────────────────────────────────

def test_extract_usage_reads_crew_output():
    assert extract_usage(_crew_output(120, 30)) == {"prompt_tokens": 120, "completion_tokens": 30}


def test_extract_usage_reads_usage_metrics_dict():
    # crewai >= 1.15 shape (also LiteAgentOutput): usage_metrics is a plain dict.
    r = SimpleNamespace(usage_metrics={"prompt_tokens": 5, "completion_tokens": 2})
    assert extract_usage(r) == {"prompt_tokens": 5, "completion_tokens": 2}


def test_extract_usage_reads_legacy_usage_metrics_object():
    # crewai < 1.15 shape: usage_metrics was the UsageMetrics object itself.
    r = SimpleNamespace(usage_metrics=UsageMetrics(prompt_tokens=9, completion_tokens=4))
    assert extract_usage(r) == {"prompt_tokens": 9, "completion_tokens": 4}


def test_extract_usage_missing_or_mocked():
    assert extract_usage(SimpleNamespace()) == {}
    assert extract_usage("plain string") == {}
    assert extract_usage(MagicMock()) == {"prompt_tokens": 0, "completion_tokens": 0}


# ── tool_failure_messages ────────────────────────────────────────────────────

def test_tool_failure_messages_lists_each_failure():
    r = _crew_output(failures=[_failure("maps_search", "timeout"), _failure("scrape", "403")])
    assert tool_failure_messages(r) == [
        "Tool 'maps_search' failed: timeout",
        "Tool 'scrape' failed: 403",
    ]


def test_tool_failure_messages_empty_for_clean_or_foreign_results():
    assert tool_failure_messages(_crew_output()) == []
    assert tool_failure_messages(MagicMock()) == []
    assert tool_failure_messages("plain string") == []


def test_tool_failure_messages_folds_repeats():
    r = _crew_output(failures=[_failure("scrape", "403")] * 3 + [_failure("scrape", "404")])
    assert tool_failure_messages(r) == [
        "Tool 'scrape' failed: 403 (×3)", "Tool 'scrape' failed: 404"]


def test_tool_failure_messages_cuts_long_multiline_errors():
    [line] = tool_failure_messages(_crew_output(failures=[_failure("t", "boom\n" + "x " * 5000)]))
    assert "\n" not in line
    assert line.startswith("Tool 't' failed: boom x")
    assert line.endswith("…") and len(line) < 350


def test_tool_failure_messages_masks_headers_before_joining_lines():
    # redact anchors headers to a line start; joining the lines first would hide them from it.
    error = "request failed\n  - cookie: foo=supersecretvalue\n  - x-api-key: topsecretkey"
    [line] = tool_failure_messages(_crew_output(failures=[_failure("t", error)]))
    assert "supersecretvalue" not in line and "topsecretkey" not in line


# ── kickoff_crew ─────────────────────────────────────────────────────────────

class _Crew:
    def __init__(self, fn):
        self._fn = fn

    def kickoff(self, inputs):
        return self._fn(inputs)


def test_kickoff_crew_stays_on_the_calling_thread_without_a_loop():
    assert kickoff_crew(_Crew(lambda _i: threading.get_ident()), {}) == threading.get_ident()


async def test_kickoff_crew_in_a_loop_uses_a_loop_free_thread_and_keeps_context():
    var = contextvars.ContextVar("run")
    var.set("run-7")

    def fn(inputs):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return threading.get_ident(), var.get(), inputs

    ident, value, inputs = kickoff_crew(_Crew(fn), {"a": 1})
    assert ident != threading.get_ident()
    assert (value, inputs) == ("run-7", {"a": 1})


@pytest.mark.parametrize("error", [ValueError("bad"), RunCancelled("run 7 was cancelled")])
async def test_kickoff_crew_in_a_loop_passes_errors_through(error):
    # RunCancelled is a BaseException: aborting a run must still unwind the browser.
    def fn(_inputs):
        raise error

    with pytest.raises(type(error)) as caught:
        kickoff_crew(_Crew(fn), {})
    assert caught.value is error


# ── FlowMixin._run_crew surfaces failures in the run log ─────────────────────

def test_run_crew_logs_tool_failures(mocker):
    result = _crew_output(10, 5, failures=[_failure("hn_fetch", "HTTP 503")])
    crew_cls = MagicMock()
    crew_cls.return_value.crew.return_value.kickoff.return_value = result
    mocker.patch("src.automation.harness.provider.resolve", return_value=(None, "openai", "gpt-4o-mini"))
    mocker.patch("src.automation.flows.hn_digest_flow.HNDigestCrew", crew_cls)
    log = mocker.patch("src.automation.flows.base.append_log")

    from src.automation.flows.hn_digest_flow import HNDigestFlow
    flow = HNDigestFlow()
    flow.kickoff(inputs={"limit": 3, "run_id": 7})

    assert mocker.call(7, "⚠ Tool 'hn_fetch' failed: HTTP 503") in log.call_args_list
    assert flow.state.usage == {"prompt_tokens": 10, "completion_tokens": 5}


# ── flows start crews through kickoff_crew only ──────────────────────────────

def test_flows_never_call_crew_kickoff_directly():
    # Inside Playwright's running loop a direct kickoff raises, and the apply
    # flows' relevance gates fail open: every job would be applied to unfiltered.
    root = Path(__file__).resolve().parents[2] / "src"
    files = [*root.glob("automation/flows/*.py"), *root.glob("jobapply/flows/*.py")]
    assert len(files) > 10
    direct = [str(p.relative_to(root)) for p in files
              if re.search(r"\.crew\(\)\s*\.kickoff\(", p.read_text(encoding="utf-8"))]
    assert direct == [], "use flows.utils.kickoff_crew(crew, inputs)"


# ── UsageMeter ───────────────────────────────────────────────────────────────

class _LLM:
    def __init__(self):
        self.p = self.c = 0

    def use(self, p, c):
        """One kickoff: the result carries this LLM's running total, as crewai's does."""
        self.p, self.c = self.p + p, self.c + c
        return _crew_output(self.p, self.c)

    def get_token_usage_summary(self):
        return UsageMetrics(prompt_tokens=self.p, completion_tokens=self.c)


def test_usage_meter_does_not_count_running_totals_twice():
    meter = UsageMeter()
    a, b = meter.track(_LLM()), meter.track(_LLM())
    meter.track(a)          # tracked once
    meter.track(None)
    for llm in (a, a, a, b):
        meter.add(llm.use(100, 10))
    assert meter.total == {"prompt_tokens": 400, "completion_tokens": 40}


def test_usage_meter_adds_results_when_the_llm_keeps_no_count():
    meter = UsageMeter()
    meter.track(MagicMock())
    meter.track(object())
    meter.add(_crew_output(5, 1))
    meter.add("plain string")
    meter.add(_crew_output(7, 2))
    assert meter.total == {"prompt_tokens": 12, "completion_tokens": 3}


def test_flows_never_add_up_kickoff_usage_themselves():
    root = Path(__file__).resolve().parents[2] / "src"
    offenders = [str(p.relative_to(root)) for p in (root / "jobapply/flows").glob("*.py")
                 if re.search(r"_tokens[\"']\]\s*\+=", p.read_text(encoding="utf-8"))]
    assert offenders == [], "use flows.utils.UsageMeter"
