"""The shared LLM-reply parsers in flows/utils and each flow's thin wrapper.

The flows used to carry five hand-written copies of the "whole text, then the
outermost {...}" JSON loop; these tests pin the behaviour the shared version
must keep for every caller (incl. each flow's own truthy vocabulary).
"""
import pytest

from src.automation.flows import greenhouse_apply_flow as gh
from src.automation.flows import linkedin_apply_flow as li
from src.automation.flows import tasker_apply_flow as tasker
from src.automation.flows import tw104_apply_flow as tw104
from src.automation.flows.utils import parse_json_obj, parse_verdict

# ── parse_json_obj ────────────────────────────────────────────────────────────


def test_parse_json_obj_whole_text():
    assert parse_json_obj('{"relevant": true, "reason": "ok"}', "relevant") == {
        "relevant": True, "reason": "ok"}


@pytest.mark.parametrize("text", [
    'Sure! Here is my verdict: {"relevant": false, "reason": "no"} Hope it helps.',
    '```json\n{"relevant": false, "reason": "no"}\n```',
    '  \n{"relevant": false, "reason": "no"}\n',
])
def test_parse_json_obj_tolerates_prose_and_fences(text):
    assert parse_json_obj(text, "relevant") == {"relevant": False, "reason": "no"}


@pytest.mark.parametrize("text", [
    "", None, "not json at all", "{broken json", '{"other": 1}',
    '["relevant"]', '"relevant"', "42",
])
def test_parse_json_obj_returns_none_when_unusable(text):
    assert parse_json_obj(text, "relevant") is None


def test_parse_json_obj_finds_object_inside_a_list():
    # The whole text is a JSON list (not a dict) → falls back to the {...} slice.
    assert parse_json_obj('[{"areas": ["a"]}]', "areas") == {"areas": ["a"]}


# ── parse_verdict ─────────────────────────────────────────────────────────────


def test_parse_verdict_maps_string_through_truthy_words():
    words = ("yes", "相關")
    assert parse_verdict('{"relevant": " YES "}', words)["relevant"] is True
    assert parse_verdict('{"relevant": "相關"}', words)["relevant"] is True
    assert parse_verdict('{"relevant": "no"}', words)["relevant"] is False
    assert parse_verdict('{"relevant": "true"}', words)["relevant"] is False  # not in words


def test_parse_verdict_leaves_non_strings_untouched():
    assert parse_verdict('{"relevant": true}', ("yes",))["relevant"] is True
    assert parse_verdict('{"relevant": 0}', ("yes",))["relevant"] == 0
    assert parse_verdict('{"relevant": null}', ("yes",))["relevant"] is None


def test_parse_verdict_keeps_other_fields_and_none_on_garbage():
    out = parse_verdict('{"relevant": "yes", "reason": "fits"}', ("yes",))
    assert out == {"relevant": True, "reason": "fits"}
    assert parse_verdict("nope", ("yes",)) is None


# ── each flow's _parse_verdict keeps its own vocabulary ──────────────────────


@pytest.mark.parametrize("mod", [tasker, tw104])
@pytest.mark.parametrize("word", ["true", "yes", "y", "1", "相關", "符合", "是", "對"])
def test_tw_flows_accept_chinese_truthy_words(mod, word):
    assert mod._parse_verdict(f'{{"relevant": "{word}"}}')["relevant"] is True


@pytest.mark.parametrize("mod", [tasker, tw104])
@pytest.mark.parametrize("word", ["false", "no", "不相關", "relevant", ""])
def test_tw_flows_reject_other_words(mod, word):
    assert mod._parse_verdict(f'{{"relevant": "{word}"}}')["relevant"] is False


@pytest.mark.parametrize("word", ["true", "yes", "y", "1", "relevant", "match", "MATCH"])
def test_linkedin_flow_truthy_words(word):
    assert li._parse_verdict(f'{{"relevant": "{word}"}}')["relevant"] is True


@pytest.mark.parametrize("word", ["相關", "是", "no", "false"])
def test_linkedin_flow_rejects_chinese_and_falsy(word):
    assert li._parse_verdict(f'{{"relevant": "{word}"}}')["relevant"] is False


@pytest.mark.parametrize("mod", [tasker, tw104, li])
def test_string_only_flows_pass_non_strings_through(mod):
    # Unchanged semantics: only string values are converted; the caller bool()s.
    assert mod._parse_verdict('{"relevant": 0}')["relevant"] == 0
    assert mod._parse_verdict('{"relevant": true}')["relevant"] is True


@pytest.mark.parametrize("mod", [tasker, tw104, li, gh])
def test_flow_parsers_fail_open_on_garbage(mod):
    assert mod._parse_verdict("I could not decide.") is None
    assert mod._parse_verdict("") is None


def test_greenhouse_verdict_still_bools_non_strings():
    assert gh._parse_verdict('{"relevant": 0}')["relevant"] is False
    assert gh._parse_verdict('{"relevant": 1}')["relevant"] is True
    assert gh._parse_verdict('```json\n{"relevant": "match"}\n```')["relevant"] is True


def test_greenhouse_reexports_shared_parser():
    # Existing imports of greenhouse_apply_flow._parse_json_obj keep working.
    assert gh._parse_json_obj is parse_json_obj


# ── tw104 _parse_areas ────────────────────────────────────────────────────────


def test_parse_areas_list():
    assert tw104._parse_areas('```json\n{"areas": ["6001001000", "", 6001002000]}\n```') == [
        "6001001000", "6001002000"]


@pytest.mark.parametrize("text", ['{"areas": "6001001000"}', '{"areas": null}', "garbage", ""])
def test_parse_areas_non_list_or_garbage_is_empty(text):
    assert tw104._parse_areas(text) == []
