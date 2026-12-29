"""RelevanceGate: one bad reply keeps the posting, an outage stops the applying."""
import json

import pytest

from src.automation.flows.utils import parse_verdict
from src.jobapply.core.funnel import Tally
from src.jobapply.core.gate import MAX_FAILURES, NoJudge, RelevanceGate, report_gate

YES, NO, JUNK = '{"relevant": true}', '{"relevant": false, "reason": "sales"}', "sorry, no idea"
DOWN = RuntimeError("503 overloaded")


def _gate(*replies, noun="job"):
    script, logs = iter(replies), []

    def ask(_title, _meta):
        reply = next(script)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    return RelevanceGate(ask, lambda t: parse_verdict(t, ("true", "yes")), logs.append, noun=noun), logs


def _keeps(gate, n):
    return [gate("t", "m")[0] for _ in range(n)]


def test_verdicts_pass_through():
    gate, logs = _gate(YES, NO)
    assert gate("t", "m") == (True, "")
    assert gate("t", "m") == (False, "sales")
    assert logs == [] and gate.held == 0


@pytest.mark.parametrize("bad", [DOWN, JUNK])
def test_a_few_failures_keep_the_posting_then_the_gate_holds(bad):
    gate, logs = _gate(*[bad] * 5)
    assert _keeps(gate, 5) == [True] * (MAX_FAILURES - 1) + [False] * (6 - MAX_FAILURES)
    assert gate.held == 6 - MAX_FAILURES
    assert "fail-open" in logs[0] and "failures in a row" in logs[-1]


def test_a_good_answer_reopens_the_gate_and_resets_the_count():
    gate, _ = _gate(DOWN, DOWN, DOWN, YES, DOWN, NO, JUNK, DOWN)
    assert _keeps(gate, 8) == [True, True, False, True, True, False, True, True]


def test_run_cancelled_is_not_counted_as_a_failure():
    from src.automation.cancellation import RunCancelled
    gate, _ = _gate(RunCancelled("run 7 was cancelled"))
    with pytest.raises(RunCancelled):
        gate("t", "m")


def test_report_puts_a_warning_first_and_only_when_something_was_held():
    gate, _ = _gate(*[DOWN] * 4, noun="case")
    result = {"warnings": ["other"]}
    report_gate(result, gate)
    assert result == {"warnings": ["other"]}
    _keeps(gate, 4)
    report_gate(result, gate)
    assert "2 case(s) skipped unjudged" in result["warnings"][0]
    assert result["warnings"][1:] == ["other"]
    report_gate(result, None)       # no task_filter: nothing to report


def test_held_postings_are_recorded_as_skipped_by_the_funnel():
    gate, _ = _gate(*[DOWN] * 3)
    tally = Tally()
    kept = [tally.relevant(gate, {"id": i}, str(i), "t", "m") for i in range(3)]
    assert kept == [True, True, False]
    assert "relevance filter unavailable" in tally.skipped[0]["reason"]


FLOWS = [
    ("greenhouse", "GreenhouseRelevanceCrew", "run_greenhouse_apply",
     {"boards": "acme", "first_name": "A", "last_name": "B", "email": "a@example.com"}),
    ("linkedin", "LinkedInRelevanceCrew", "run_linkedin_apply", {"keywords": "python"}),
    ("tasker", "TaskerRelevanceCrew", "run_tasker_apply",
     {"category_ids": "110", "min_charge": 1000, "max_charge": 2000}),
    ("tw104", "TW104RelevanceCrew", "run_tw104_apply", {"keyword": "python"}),
]


@pytest.mark.parametrize("name,crew,runner,inputs", FLOWS, ids=[f[0] for f in FLOWS])
def test_each_flow_stops_applying_and_reports_it_when_the_judge_is_down(
        mocker, name, crew, runner, inputs):
    import importlib
    module = importlib.import_module(f"src.jobapply.flows.{name}_apply_flow")
    flow_cls = next(v for k, v in vars(module).items() if k.lower() == f"{name}applyflow")
    mocker.patch("src.automation.harness.provider.resolve",
                 return_value=(mocker.MagicMock(), "openai", "gpt-4o-mini"))
    mocker.patch.object(module, crew).return_value.crew.return_value.kickoff.side_effect = DOWN
    kept = []

    def run(**kwargs):
        kept.extend(kwargs["relevance_fn"]("t", "m")[0] for _ in range(5))
        return {"applied": [], "skipped": [], "warnings": []}

    mocker.patch.object(module, runner, side_effect=run)
    raw = flow_cls().kickoff(inputs={**inputs, "task_filter": "backend only"})

    assert kept == [True, True, False, False, False]
    assert "3 " in json.loads(raw)["warnings"][0]


ALL_FLOWS = [*FLOWS,
             ("ats", "", "run_ats_apply",
              {"boards": "lever:acme", "first_name": "A", "last_name": "B", "email": "a@example.com"}),
             ("seek", "", "run_seek_apply", {"keywords": "python"})]


@pytest.mark.parametrize("name,_crew,runner,inputs", ALL_FLOWS, ids=[f[0] for f in ALL_FLOWS])
def test_a_filtered_run_fails_before_opening_a_site_when_no_llm_loads(
        mocker, name, _crew, runner, inputs):
    import importlib
    module = importlib.import_module(f"src.jobapply.flows.{name}_apply_flow")
    flow_cls = next(v for k, v in vars(module).items() if k.lower() == f"{name}applyflow")
    mocker.patch("src.automation.harness.provider.resolve",
                 side_effect=OSError("API key for provider 'openai' is not set."))
    run = mocker.patch.object(module, runner,
                              return_value={"applied": [], "skipped": [], "warnings": []})

    with pytest.raises(NoJudge, match="API key for provider 'openai' is not set"):
        flow_cls().kickoff(inputs={**inputs, "task_filter": "backend only"})
    run.assert_not_called()

    flow_cls().kickoff(inputs=inputs)       # without a filter the LLM stays optional
    run.assert_called_once()


def test_no_judge_is_not_mistaken_for_a_model_outage():
    # The executor would retry the same missing key across every fallback model.
    from src.automation.harness.provider import _is_retriable
    assert not _is_retriable(NoJudge("API key for provider 'openai' is not set."))
