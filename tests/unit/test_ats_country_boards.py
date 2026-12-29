"""scripts/ats_country_boards.py — candidates, board checks, ranking, rendering (no network)."""
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from src.jobapply.core.board import BoardMissing
from src.jobapply.tools.ats_router import parse_board_ref

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ats_country_boards.py"
_spec = importlib.util.spec_from_file_location("ats_country_boards", _PATH)
acb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acb)


def _job(title, location, url=None):
    return {"title": title, "location": location, "url": url or f"https://x/{title}/{location}"}


# ── candidates ───────────────────────────────────────────────────────────────

def test_candidates_from_aggregator_list():
    out = acb.candidates_from("json_list:ashby", json.dumps(["openai", " ", "Notion"]))
    assert out["ashby"] == {"openai", "Notion"} and out["lever"] == set()


def test_candidates_from_any_text_uses_the_router():
    text = json.dumps([
        {"url": "https://jobs.lever.co/palantir/11111111-1111-1111-1111-111111111111"},
        {"url": "https://jobs.ashbyhq.com/openai/application"},
        {"url": "https://apply.workable.com/huggingface/j/ABC123DEF/"},
        {"url": "https://boards.greenhouse.io/figma"},          # not this scanner's platform
        {"url": "https://jobs.workable.com/view/x"},            # Workable's own site, not an account
        {"url": "https://ngc.wd1.myworkdayjobs.com/Ext/job/US/Engineer_R1"},
    ])
    out = acb.candidates_from("urls", text)
    assert out == {"lever": {"palantir"}, "ashby": {"openai"}, "workable": {"huggingface"},
                   "workday": {"ngc.wd1/Ext"}}


def test_clean_drops_junk_names():
    assert acb.clean(["a", "ok", "x" * 90, "has/slash", "ok"]) == ["ok"]
    # Workday tokens are tenant.wdN/site: the slash is part of the name.
    assert acb.clean(["ngc.wd1/Northrop_Grumman_External_Site"], "workday") == [
        "ngc.wd1/Northrop_Grumman_External_Site"]


# ── checking one board ───────────────────────────────────────────────────────

def _status_error(code):
    req = httpx.Request("GET", "https://x")
    return httpx.HTTPStatusError("boom", request=req, response=httpx.Response(code, request=req))


class _Adapter:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def discover(self, client, ref):
        self.calls += 1
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def adapters(monkeypatch):
    table = {}
    monkeypatch.setattr(acb, "ADAPTERS", table)
    monkeypatch.setattr(acb.time, "sleep", lambda _s: None)
    return table


def test_live_board_keeps_title_location_url(adapters):
    adapters["lever"] = _Adapter([{"title": "SWE", "location": "Taipei", "url": "u", "job_id": "1",
                                   "platform": "lever", "token": "x"}])
    assert acb.check_board(None, "lever", "x", acb.Gate(0)) == (
        "live", [{"title": "SWE", "location": "Taipei", "url": "u"}])


@pytest.mark.parametrize("error", [BoardMissing("no such Lever site"), _status_error(404)])
def test_404_is_dead(adapters, error):
    adapters["lever"] = _Adapter(error)
    assert acb.check_board(None, "lever", "x", acb.Gate(0)) == ("dead", None)


@pytest.mark.parametrize("code", [403, 429, 503])
def test_throttling_pauses_and_retries_never_dead(adapters, code):
    adapters["ashby"] = _Adapter(_status_error(code), [])
    gate = acb.Gate(0)
    assert acb.check_board(None, "ashby", "x", gate) == ("live", [])
    assert adapters["ashby"].calls == 2 and gate.open.is_set()


def test_a_board_that_never_answers_is_unknown(adapters):
    adapters["workable"] = _Adapter(*[httpx.ConnectError("down")] * 6)
    assert acb.check_board(None, "workable", "x", acb.Gate(0)) == ("unknown", None)


# ── report ───────────────────────────────────────────────────────────────────

CACHE = {"date": "2026-11-19", "platforms": {
    "lever": {"candidates": 10, "dead": [], "boards": {
        "acme": [_job("Software Engineer", "Taipei, Taiwan"), _job("Sales Manager", "Taipei, Taiwan")]}},
    "ashby": {"candidates": 5, "dead": [], "boards": {
        "beta": [_job("Backend Engineer", "Taipei"), _job("ML Engineer", "Hsinchu, Taiwan"),
                 _job("Backend Engineer", "Tokyo, Japan")]}},
    "workable": {"candidates": 3, "dead": [], "boards": {"gamma": [_job("Designer", "Taipei")]}},
}}


def test_rank_across_platforms_filters_titles_and_country():
    rows = acb.rank(CACHE, acb.COUNTRIES["taiwan"])
    assert [(p, b, len(r)) for p, b, r in rows] == [("ashby", "beta", 2), ("lever", "acme", 1)]


def test_render_issue_input_block_pastes_into_ats_apply():
    rows = acb.rank(CACHE, acb.COUNTRIES["taiwan"])
    title, body = acb.render_issue(acb.COUNTRIES["taiwan"], rows, CACHE)
    assert title.startswith("Taiwan: 2 Lever/Ashby companies")
    boards_line = next(ln for ln in body.splitlines() if ln.startswith("boards:"))
    tokens = [t.strip() for t in boards_line.split(":", 1)[1].split(",")]
    assert tokens == ["ashby:beta", "lever:acme"]
    assert all(parse_board_ref(t) is not None for t in tokens)          # ats_apply accepts them
    assert "[beta](https://jobs.ashbyhq.com/beta) | ashby | 2 |" in body
    assert "about 18 candidate board names" in body and "3 were live boards" in body


def test_report_without_cache_exits(tmp_path):
    args = type("A", (), {"list": False, "name": None, "countries": ["taiwan"],
                          "cache": str(tmp_path / "none.json"), "out_dir": str(tmp_path)})()
    with pytest.raises(SystemExit, match="run `scan` first"):
        acb.report(args)


def test_workday_rows_link_to_the_board_and_say_manual():
    cache = {"date": "2026-11-19", "platforms": {"workday": {"candidates": 1, "dead": [], "boards": {
        "ngc.wd1/Ext": [_job("Software Engineer", "Taipei, Taiwan")]}}}}
    rows = acb.rank(cache, acb.COUNTRIES["taiwan"])
    title, body = acb.render_issue(acb.COUNTRIES["taiwan"], rows, cache)
    assert title.startswith("Taiwan: 1 Workday companies")
    assert "[ngc.wd1/Ext](https://ngc.wd1.myworkdayjobs.com/Ext) | workday |" in body
    assert "listed for manual apply" in body
    assert parse_board_ref("workday:ngc.wd1/Ext") is not None


def test_scanner_searches_workday_and_passes_no_hint_elsewhere(adapters):
    seen = {}

    class Hinted:
        def discover(self, client, ref, search=()):
            seen[ref.platform] = search
            return []

    class Old:                                                   # pre-hint signature
        def discover(self, client, ref):
            seen[ref.platform] = "no hint"
            return []
    adapters["workday"], adapters["lever"] = Hinted(), Old()
    acb.check_board(None, "workday", "ngc.wd1/Ext", acb.Gate(0))
    acb.check_board(None, "lever", "x", acb.Gate(0))
    assert seen == {"workday": ("engineer",), "lever": "no hint"}


# ── harvest / report (shared with the Greenhouse scanner) ────────────────────

class _Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return self


class _Client:
    def __init__(self, bodies):
        self.bodies, self.fetched = bodies, []

    def get(self, url, **_kw):
        self.fetched.append(url)
        return _Resp(self.bodies.get(url, "[]"))


def test_harvest_skips_lists_for_platforms_not_scanned(capsys):
    lever_list = next(u for _, u, k in acb.SOURCES if k == "json_list:lever")
    ashby_list = next(u for _, u, k in acb.SOURCES if k == "json_list:ashby")
    client = _Client({lever_list: json.dumps(["acme"])})
    names = acb.harvest(client, ["workday"])
    assert lever_list not in client.fetched and ashby_list not in client.fetched
    assert all(k == "urls" for _, u, k in acb.SOURCES if u in client.fetched)
    assert names == {"workday": set()}
    names = acb.harvest(_Client({lever_list: json.dumps(["acme"])}), ["lever"])
    assert names == {"lever": {"acme"}}


def test_adapters_come_from_the_ats_apply_registry():
    assert set(acb.ADAPTERS) == set(acb.PLATFORMS)
    assert all(a.platform == p for p, a in acb.ADAPTERS.items())


def _report_args(tmp_path, cache_path, **kw):
    base = {"list": False, "name": None, "countries": ["taiwan"], "cache": str(cache_path),
            "out_dir": str(tmp_path / "out"), "create_issue": False, "repo": None}
    return type("A", (), {**base, **kw})()


def test_report_writes_one_markdown_per_country(tmp_path, capsys):
    cache_path = tmp_path / "c.json"
    cache_path.write_text(json.dumps(CACHE))
    acb.report(_report_args(tmp_path, cache_path))
    out = tmp_path / "out" / f"taiwan_{CACHE['date']}.md"
    assert out.read_text().startswith("**Lever / Ashby**")
    assert "2 companies, 3 roles" in capsys.readouterr().out


def test_report_create_issue_calls_gh(tmp_path, monkeypatch):
    cache_path = tmp_path / "c.json"
    cache_path.write_text(json.dumps(CACHE))
    cmds = []
    monkeypatch.setattr(acb.gcb.subprocess, "run", lambda cmd, check: cmds.append(cmd))
    acb.report(_report_args(tmp_path, cache_path, create_issue=True, repo="o/r"))
    assert len(cmds) == 1 and cmds[0][:3] == ["gh", "issue", "create"]
    assert cmds[0][-2:] == ["--repo", "o/r"]
