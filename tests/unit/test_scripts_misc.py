"""Small helpers of scripts/run_evals.py, scripts/ats_live_smoke.py and scripts/smoke_test.py
(no network, no LLM)."""
import importlib.util
import json
from pathlib import Path

import pytest

from src.automation.harness import provider

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(script):
    spec = importlib.util.spec_from_file_location(script, _SCRIPTS / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_evals = _load("run_evals")
live_smoke = _load("ats_live_smoke")
smoke = _load("smoke_test")


# ── run_evals ────────────────────────────────────────────────────────────────

@pytest.fixture
def keys(monkeypatch):
    """Providers listed here have a key; the check goes through provider.has_api_key."""
    have: set[str] = set()
    monkeypatch.setattr(provider, "has_api_key", lambda p: p in have)
    return have


def test_pick_provider_follows_the_auto_order(keys):
    keys |= {"anthropic", "gemini"}
    assert run_evals._pick_provider(None) == "gemini"


def test_pick_provider_honours_a_request_only_with_a_key(keys):
    keys.add("openai")
    assert run_evals._pick_provider("openai") == "openai"
    assert run_evals._pick_provider("anthropic") is None


def test_pick_provider_none_without_keys(keys):
    assert run_evals._pick_provider(None) is None


def test_auto_order_names_only_catalog_providers():
    assert set(run_evals._PROVIDER_ORDER) <= set(provider._CATALOG)


def test_write_json_is_pretty_utf8_with_trailing_newline(tmp_path):
    out = tmp_path / "b.json"
    run_evals._write_json(out, {"scores": {"x": 1}, "name": "台北"})
    text = out.read_text(encoding="utf-8")
    assert text.endswith("}\n") and "台北" in text and '\n  "scores"' in text
    assert json.loads(text) == {"scores": {"x": 1}, "name": "台北"}


def test_offline_tier_counts_cases_per_job_type(capsys):
    assert run_evals._offline() == 0
    out = capsys.readouterr().out
    assert "✓ hacker_news_digest: 2 case(s)" in out


# ── ats_live_smoke ───────────────────────────────────────────────────────────

def test_split_drops_blanks():
    assert live_smoke._split(" a, ,b ,") == ["a", "b"]
    assert live_smoke._split("") == []


def test_main_checks_boards_then_sources(monkeypatch, capsys):
    calls = []

    def fake_check(board, workdir, scans, source=""):
        calls.append((board, source))
        if source == "bad":
            raise RuntimeError("boom")
        return "ok", "fine"

    monkeypatch.setattr(live_smoke, "check_board", fake_check)
    monkeypatch.setattr("sys.argv", ["x", "--boards", "lever:a, ashby:b", "--sources", "hn,bad"])
    assert live_smoke.main() == 1                       # the raising source is FAILED
    assert calls == [("lever:a", ""), ("ashby:b", ""), ("", "hn"), ("", "bad")]
    out = capsys.readouterr().out
    assert "== source:hn" in out and "RuntimeError: boom" in out


# ── smoke_test.Runner ────────────────────────────────────────────────────────

def test_runner_counts_pass_skip_fail(capsys):
    r = smoke.Runner()
    r.check("ok", lambda: "detail")

    def skip():
        raise smoke._Skip("nope")

    def fail():
        raise AssertionError("bad")

    r.check("skip", skip)
    r.check("fail", fail)
    assert (r.passed, r.skipped, r.failed) == (1, 1, 1)
    assert r.failures == ["fail: bad"]
