"""Offline contract tests: real crewai Agent/Task/Crew kickoffs driven by a scripted LLM.

Every other test mocks the crew away, so nothing exercised crewai's own execution
loop. These run it for real (no network, no API key) and pin the parts of its
behaviour this codebase depends on — the ReAct loop, token-usage aggregation and
tool-failure recording, sync kickoff inside a running event loop — so a crewai
upgrade that changes them fails here.
"""
import threading
from types import SimpleNamespace

import pytest
from crewai import Agent, Crew, Process, Task
from crewai.llms.base_llm import BaseLLM
from crewai.tools import BaseTool

from src.automation.crews.dynamic_crew import DynamicCrew
from src.automation.flows.utils import (
    UsageMeter,
    extract_usage,
    kickoff_crew,
    tool_failure_messages,
)


class ScriptedLLM(BaseLLM):
    """Returns canned replies in order and reports fixed usage per call."""

    def __init__(self, replies: list[str]):
        super().__init__(model="scripted-test-model")
        self._replies = list(replies)
        self.prompts: list = []

    def call(self, messages, *args, **kwargs):
        self.prompts.append(messages)
        self._track_token_usage_internal({"prompt_tokens": 11, "completion_tokens": 7})
        return self._replies.pop(0)

    def supports_function_calling(self) -> bool:
        return False


class FailingTool(BaseTool):
    name: str = "flaky_fetch"
    description: str = "Fetches a page. Always fails in this test."

    def _run(self, **kwargs):
        raise RuntimeError("upstream 503")


def test_dynamic_crew_kickoff_returns_answer_and_usage():
    llm = ScriptedLLM(['Thought: I know it.\nFinal Answer: {"summary": "hi"}'])
    definition = SimpleNamespace(
        name="Summarizer", instructions="Summarize the text.", output_hint="",
    )

    result = DynamicCrew(definition, {"text": "hello world"}, llm=llm).crew().kickoff()

    assert result.raw == '{"summary": "hi"}'
    assert extract_usage(result) == {"prompt_tokens": 11, "completion_tokens": 7}
    assert tool_failure_messages(result) == []
    # The declared inputs reach the prompt.
    assert "hello world" in str(llm.prompts[0])


def test_failed_tool_call_is_recorded_while_crew_still_finishes():
    llm = ScriptedLLM([
        "Thought: fetch it.\nAction: flaky_fetch\nAction Input: {}",
        'Thought: fetch failed, answer anyway.\nFinal Answer: {"ok": false}',
    ])
    agent = Agent(role="r", goal="g", backstory="b", tools=[FailingTool()],
                  llm=llm, max_iter=3, verbose=False)
    task = Task(description="Fetch the page.", expected_output="JSON", agent=agent)

    result = Crew(agents=[agent], tasks=[task], process=Process.sequential).kickoff()

    assert result.raw == '{"ok": false}'
    assert tool_failure_messages(result) == ["Tool 'flaky_fetch' failed: upstream 503"]
    # Usage aggregates across both LLM calls in the run.
    assert extract_usage(result) == {"prompt_tokens": 22, "completion_tokens": 14}


def _answer_crew(answer: str = '{"relevant": true}') -> Crew:
    llm = ScriptedLLM([f"Thought: done.\nFinal Answer: {answer}"])
    agent = Agent(role="judge", goal="g", backstory="b", llm=llm, verbose=False)
    task = Task(description="Judge {job_title}.", expected_output="JSON", agent=agent)
    return Crew(agents=[agent], tasks=[task])


async def test_sync_kickoff_inside_running_loop_raises():
    # The crewai behaviour kickoff_crew works around: Playwright's sync API keeps a
    # loop running in its thread, and a plain kickoff() there refuses to run.
    with pytest.raises(RuntimeError, match="running event loop"):
        _answer_crew().kickoff(inputs={"job_title": "Python dev"})


async def test_kickoff_crew_works_inside_running_loop():
    result = kickoff_crew(_answer_crew(), {"job_title": "Python dev"})
    assert result.raw == '{"relevant": true}'
    assert extract_usage(result) == {"prompt_tokens": 11, "completion_tokens": 7}


def test_kickoff_crew_without_loop_runs_inline():
    assert kickoff_crew(_answer_crew(), {"job_title": "Python dev"}).raw == '{"relevant": true}'


def test_kickoff_crew_works_inside_sync_playwright():
    """The real thing: Playwright's sync API keeps a loop running in the run's worker thread."""
    from playwright.sync_api import sync_playwright
    box = {}

    def worker():
        try:
            with sync_playwright():
                with pytest.raises(RuntimeError, match="running event loop"):
                    _answer_crew().kickoff(inputs={"job_title": "Python dev"})
                box["raw"] = kickoff_crew(_answer_crew(), {"job_title": "Python dev"}).raw
        except BaseException as exc:  # noqa: BLE001 — reported by the assert below
            box["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(60)
    assert box == {"raw": '{"relevant": true}'}


async def test_apply_relevance_gate_still_filters_inside_running_loop(mocker):
    # The gate fails open, so a kickoff that raised here would let every job through.
    from src.jobapply.flows import greenhouse_apply_flow as flow
    llm = ScriptedLLM([
        'Thought: no.\nFinal Answer: {"relevant": false, "reason": "sales role"}',
        'Thought: yes.\nFinal Answer: {"relevant": true, "reason": "backend"}',
    ])
    mocker.patch("src.automation.harness.provider.resolve", return_value=(llm, "p", "m"))
    log = mocker.patch.object(flow, "append_log")
    state = SimpleNamespace(
        run_id=1, llm_provider="", llm_model="", task_filter="backend only", tailor_resume=False,
        candidate_background="", answer_from_resume=False, extra_answers="", resume_path="")

    relevance_fn, _answer, _tailor, usage = flow.build_llm_callbacks(state)

    assert relevance_fn("Account Executive", "Berlin") == (False, "sales role")
    assert relevance_fn("Backend Engineer", "Berlin") == (True, "backend")
    # Totals are read from the LLM's running count, not summed per kickoff.
    assert usage == {"prompt_tokens": 22, "completion_tokens": 14}
    assert "fail-open" not in str(log.call_args_list)


def test_usage_meter_matches_real_crewai_totals():
    llm = ScriptedLLM(["Thought: x\nFinal Answer: ok"] * 3)
    meter = UsageMeter()
    meter.track(llm)
    for _ in range(3):
        agent = Agent(role="r", goal="g", backstory="b", llm=llm)
        meter.add(Crew(agents=[agent], tasks=[
            Task(description="d", expected_output="e", agent=agent)]).kickoff())
    assert meter.total == {"prompt_tokens": 33, "completion_tokens": 21}


@pytest.mark.parametrize("name,runner,inputs", [
    ("tw104", "run_tw104_apply", {"keyword": "python"}),
    ("linkedin", "run_linkedin_apply", {"keywords": "python"}),
    ("tasker", "run_tasker_apply", {"category_ids": "110", "min_charge": 1000, "max_charge": 2000}),
])
def test_apply_flows_report_real_token_usage(mocker, name, runner, inputs):
    import importlib
    module = importlib.import_module(f"src.jobapply.flows.{name}_apply_flow")
    flow_cls = next(v for k, v in vars(module).items() if k.lower() == f"{name}applyflow")
    llm = ScriptedLLM(['Thought: x\nFinal Answer: {"relevant": true, "reason": "ok"}'] * 4)
    mocker.patch("src.automation.harness.provider.resolve", return_value=(llm, "p", "m"))

    def run(**kwargs):
        for _ in range(4):
            assert kwargs["relevance_fn"]("t", "m") == (True, "ok")
        return {"applied": [], "skipped": [], "warnings": []}

    mocker.patch.object(module, runner, side_effect=run)
    flow = flow_cls()
    flow.kickoff(inputs={**inputs, "task_filter": "backend only"})
    assert flow.state.usage == {"prompt_tokens": 44, "completion_tokens": 28}
