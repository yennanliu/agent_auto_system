"""Failed tool calls travel from the crew to the run's result, not only its log."""
import json
from types import SimpleNamespace

import pytest

from src.automation import executor, reflection


def _patch_crew(mocker, raw, failures):
    result = SimpleNamespace(raw=raw, token_usage=None, tool_failures=[
        SimpleNamespace(tool_name=t, message=m) for t, m in failures])
    mocker.patch("src.automation.harness.provider.resolve", return_value=(None, "openai", "gpt-4o-mini"))
    crew = mocker.patch("src.automation.flows.hn_digest_flow.HNDigestCrew")
    crew.return_value.crew.return_value.kickoff.return_value = result
    mocker.patch("src.automation.executor.append_log")
    mocker.patch("src.automation.flows.base.append_log")


async def _run():
    result, _usage, _serve = await executor._run_flow(
        1, "hacker_news_digest", {"limit": 3}, "openai", "gpt-4o-mini")
    return result


async def test_failed_tool_calls_reach_the_result(mocker):
    _patch_crew(mocker, json.dumps({"stories": [], "warnings": ["slow"]}), [("hn_fetch", "HTTP 503")])
    assert await _run() == {
        "stories": [], "warnings": ["slow", "Tool 'hn_fetch' failed: HTTP 503"]}


async def test_a_clean_run_gets_no_warnings_key(mocker):
    _patch_crew(mocker, '{"stories": []}', [])
    assert await _run() == {"stories": []}


@pytest.mark.parametrize("result,expected", [
    ({"warnings": None}, {"warnings": ["x"]}),
    ({"warnings": "one"}, {"warnings": ["one", "x"]}),
    ([1, 2], [1, 2]),       # nowhere to put a warning
])
def test_odd_result_shapes(result, expected):
    assert executor._with_tool_failures(result, SimpleNamespace(tool_failures=["x"])) == expected


def test_a_flow_without_the_field_is_left_alone():
    result = {"a": 1}
    assert executor._with_tool_failures(result, SimpleNamespace()) is result


def test_reflection_calls_the_run_partial():
    entry = reflection.make_entry(
        job_type="hacker_news_digest", run_id=1, status="success",
        result={"stories": [1], "warnings": ["Tool 'hn_fetch' failed: HTTP 503"]})
    assert reflection.PARTIAL in str(entry)
    assert "hn_fetch" in str(entry)


def test_tool_failures_do_not_carry_an_empty_result_past_validation():
    from src.automation.harness.validator import validate
    failure = "Tool 'hn_fetch' failed: HTTP 503 from the upstream server"
    assert not validate("custom:x", {"message": "", "warnings": [failure]}).valid
    # Other warnings still count, as they did before.
    assert validate("custom:x", {"items": [], "warnings": ["the site listed no items today"]}).valid
