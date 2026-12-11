"""Employer resolver (part 3 of doc/remote-boards-apply-design.md): board leads →
the same job on the employer's own ATS board. No network: boards are fakes."""
import datetime
import json

import pytest

from src.automation.tools import ats_apply_tool as ats
from src.automation.tools import ats_resolver as res
from src.automation.tools import ats_sources as src
from src.automation.tools.ats_router import BoardRef

TODAY = datetime.date(2026, 12, 11)


class _Throttled(Exception):
    class response:  # noqa: N801 — mimics httpx.HTTPStatusError.response
        status_code = 429


class _Boards:
    """discover(adapter, client, ref) over a fixed {(platform, token): [titles]}."""

    def __init__(self, boards, throttle=()):
        self.boards, self.throttle, self.calls = boards, set(throttle), []

    def __call__(self, adapter, client, ref):
        self.calls.append((ref.platform, ref.company))
        if (ref.platform, ref.company) in self.throttle:
            raise _Throttled()
        if (ref.platform, ref.company) not in self.boards:
            raise RuntimeError(f"no such {ref.platform} board")
        return [{"platform": ref.platform, "token": ref.company, "job_id": f"{ref.company}-{i}",
                 "title": t, "url": f"https://{ref.platform}.example/{ref.company}/{i}",
                 **({"region": "eu"} if ref.company.endswith("-eu") else {})}
                for i, t in enumerate(self.boards[(ref.platform, ref.company)])]


ADAPTERS = {p: object() for p in res.RESOLVER_PLATFORMS}


def _lead(company, title, source="himalayas", slug=""):
    return {"source": source, "company": company, "title": title, "url": f"https://board.example/{company}",
            "source_url": f"https://board.example/{company}", "email": "",
            **({"company_slug": slug} if slug else {})}


def _resolve(tmp_path, leads, boards, *, board_caches=(), cache=None, **kw):
    path = tmp_path / "resolver.json"
    if cache is not None:
        path.write_text(json.dumps(cache))
    out = res.resolve_employers(None, leads, ADAPTERS, boards, cache_path=str(path),
                                board_cache_paths=board_caches, sleep=lambda _s: None, today=TODAY, **kw)
    out["cache"] = json.loads(path.read_text()) if path.exists() else {}
    return out


def test_candidate_tokens_and_title_normalisation():
    assert res.candidate_tokens("Grafana Labs") == ["grafanalabs", "grafana-labs"]
    assert res.candidate_tokens("Remote People", "remote-people") == ["remotepeople", "remote-people"]
    assert res.candidate_tokens("6sense") == ["6sense"]
    assert res.candidate_tokens("") == []
    assert res.norm_title("Civil/Structural  Forensic Engineering") == "civil structural forensic engineering"


def test_live_probe_resolves_only_when_the_board_lists_the_same_title(tmp_path):
    boards = _Boards({("lever", "airalo"): ["Marketing Lead - US", "Designer"],
                      ("greenhouse", "collibra"): ["Staff Customer Engineer"]})
    leads = [_lead("Airalo", "Marketing Lead - US", slug="airalo"),
             _lead("Collibra", "Principal Engineer"),                  # board found, title not on it
             _lead("Nowhere Inc", "Engineer")]                         # no board anywhere
    out = _resolve(tmp_path, leads, boards)
    assert out["refs"] == [BoardRef("lever", "airalo", "airalo-0")]
    assert [r["board"] for r in out["resolved"]] == ["lever:airalo"]
    assert out["resolved"][0]["url"] == "https://lever.example/airalo/0"
    assert [m["company"] for m in out["manual"]] == ["Collibra", "Nowhere Inc"]
    # Platforms are tried in order, stopping at the first board found.
    assert boards.calls[:2] == [("greenhouse", "airalo"), ("lever", "airalo")]
    assert out["cache"]["airalo"]["platform"] == "lever"
    assert out["cache"]["collibra"]["platform"] == "greenhouse"
    assert out["cache"]["nowhereinc"] == {"platform": None, "at": "2026-12-11"}


def test_a_token_match_without_the_title_is_never_applied_to(tmp_path):
    # "remotepeople" exists on Greenhouse — but is it this company? Only the title can say.
    boards = _Boards({("greenhouse", "remotepeople"): ["Sales Manager"]})
    out = _resolve(tmp_path, [_lead("Remote People", "Full Stack Engineer (China)")], boards)
    assert out["refs"] == [] and out["resolved"] == [] and len(out["manual"]) == 1


def test_fresh_cache_answers_without_probing(tmp_path):
    boards = _Boards({("ashby", "clickhouse"): ["Senior Platform Engineer"]})
    cache = {"clickhouse": {"platform": "ashby", "at": "2026-12-08"},     # hit, 3 days old
             "nowhere": {"platform": None, "at": "2026-11-20"}}           # miss, 21 days old
    out = _resolve(tmp_path, [_lead("ClickHouse", "Senior Platform Engineer"), _lead("Nowhere", "X")],
                   boards, cache=cache)
    assert out["refs"] == [BoardRef("ashby", "clickhouse", "clickhouse-0")]
    assert boards.calls == [("ashby", "clickhouse")]                   # one listing, no probing


def test_stale_cache_entries_are_probed_again(tmp_path):
    boards = _Boards({("greenhouse", "nowhere"): ["X"]})
    cache = {"nowhere": {"platform": None, "at": "2026-10-01"}}           # miss, 71 days old
    out = _resolve(tmp_path, [_lead("Nowhere", "X")], boards, cache=cache)
    assert out["refs"] == [BoardRef("greenhouse", "nowhere", "nowhere-0")]
    assert out["cache"]["nowhere"]["platform"] == "greenhouse"


def test_scan_caches_name_the_platform(tmp_path):
    gh = tmp_path / "greenhouse_boards.json"
    gh.write_text(json.dumps({"boards": {"6sense": []}, "dead": []}))
    other = tmp_path / "ats_boards.json"
    other.write_text(json.dumps({"platforms": {"workable": {"boards": {"acme": []}}}}))
    boards = _Boards({("greenhouse", "6sense"): ["Staff Engineer"], ("workable", "acme"): ["Designer"]})
    out = _resolve(tmp_path, [_lead("6sense", "Staff Engineer"), _lead("Acme", "Designer")], boards,
                   board_caches=(str(gh), str(other), str(tmp_path / "missing.json")))
    assert len(out["refs"]) == 2
    assert boards.calls == [("greenhouse", "6sense"), ("workable", "acme")]   # straight to the platform


def test_a_throttle_skips_only_that_platform_and_is_not_a_miss(tmp_path):
    boards = _Boards({("lever", "later"): ["Engineer"]}, throttle={("greenhouse", "first")})
    out = _resolve(tmp_path, [_lead("First", "Engineer"), _lead("Later", "Engineer")], boards)
    assert ("greenhouse", "later") not in boards.calls                  # Greenhouse skipped from then on
    assert ("lever", "first") in boards.calls                            # the others still asked
    assert out["refs"] == [BoardRef("lever", "later", "later-0")]
    assert any("greenhouse throttled" in w for w in out["warnings"])
    # A miss everywhere it could ask; Greenhouse is left for a later run.
    assert out["cache"]["first"] == {"platform": None, "at": "2026-12-11", "unasked": ["greenhouse"]}


def test_all_platforms_throttled_stops_the_run(tmp_path):
    boards = _Boards({}, throttle={(p, "a") for p in res.RESOLVER_PLATFORMS})
    out = _resolve(tmp_path, [_lead("A", "X"), _lead("B", "X")], boards)
    assert {c for _p, c in boards.calls} == {"a"} and out["cache"] == {}


def test_request_budget_caps_live_probing(tmp_path, monkeypatch):
    monkeypatch.setattr(res, "MAX_PROBE_REQUESTS", 4)
    boards = _Boards({})
    out = _resolve(tmp_path, [_lead("Grafana Labs", "X"), _lead("B", "X")], boards)
    assert len(boards.calls) == 4 and "b" not in out["cache"]           # B never asked: nothing known
    assert out["cache"]["grafanalabs"]["unasked"] == ["ashby", "workable", "recruitee", "teamtailor"]
    assert out["cache"]["grafana-labs"]["unasked"] == ["ashby"]
    # The next run asks only what is left.
    monkeypatch.setattr(res, "MAX_PROBE_REQUESTS", 120)
    later = _Boards({("teamtailor", "grafanalabs"): ["X"]})
    out = _resolve(tmp_path, [_lead("Grafana Labs", "X")], later, cache=out["cache"])
    assert later.calls == [("ashby", "grafanalabs"), ("workable", "grafanalabs"),
                           ("recruitee", "grafanalabs"), ("teamtailor", "grafanalabs")]
    assert out["refs"] == [BoardRef("teamtailor", "grafanalabs", "grafanalabs-0")]


def test_company_budget_caps_live_probing(tmp_path, monkeypatch):
    monkeypatch.setattr(res, "MAX_COMPANIES", 1)
    boards = _Boards({("greenhouse", "b"): ["Engineer"]})
    out = _resolve(tmp_path, [_lead("A", "Engineer"), _lead("B", "Engineer")], boards)
    assert {c for _p, c in boards.calls} == {"a"} and out["refs"] == []


def test_companies_with_more_leads_are_looked_up_first(tmp_path, monkeypatch):
    monkeypatch.setattr(res, "MAX_COMPANIES", 1)
    boards = _Boards({("greenhouse", "canonical"): ["A", "B"]})
    leads = [_lead("Solo", "A"), _lead("Canonical", "A"), _lead("Canonical", "B")]
    out = _resolve(tmp_path, leads, boards)
    assert len(out["refs"]) == 2 and [m["company"] for m in out["manual"]] == ["Solo"]


def test_each_company_is_looked_up_once_and_other_sources_pass_through(tmp_path):
    boards = _Boards({("lever", "acme-eu"): ["Backend Engineer", "Data Engineer"]})
    leads = [_lead("Acme EU", "Backend Engineer"), _lead("hn post", "Acme | Eng", source="hn"),
             _lead("Acme EU", "Data Engineer", source="jobicy"), _lead("Acme EU", "Backend Engineer")]
    out = _resolve(tmp_path, leads, boards)
    assert [r.job_id for r in out["refs"]] == ["acme-eu-0", "acme-eu-1"]
    assert out["refs"][0].region == "eu"
    assert [m["source"] for m in out["manual"]] == ["hn"]                # HN posts are not looked up
    # Both spellings per big-three platform until Lever answers — once for all three leads.
    assert boards.calls == [("greenhouse", "acmeeu"), ("greenhouse", "acme-eu"),
                            ("lever", "acmeeu"), ("lever", "acme-eu")]


def test_narrow_platforms_get_only_the_compact_token(tmp_path):
    boards = _Boards({})
    out = _resolve(tmp_path, [_lead("Grafana Labs", "X")], boards)
    assert boards.calls == [(p, t) for p in res._WIDE for t in ("grafanalabs", "grafana-labs")] + [
        (p, "grafanalabs") for p in res._NARROW]
    assert out["cache"]["grafanalabs"]["platform"] is None and out["cache"]["grafana-labs"]["platform"] is None


def test_no_board_leads_means_no_work(tmp_path):
    boards = _Boards({})
    out = _resolve(tmp_path, [_lead("x", "y", source="hn")], boards)
    assert boards.calls == [] and out["manual"] and not (tmp_path / "resolver.json").exists()


# ── inside run_ats_apply ─────────────────────────────────────────────────────

class _Adapter(ats.Adapter):
    def __init__(self, platform, boards):
        self.platform, self.label, self.boards, self.applied = platform, platform, boards, []

    def discover(self, client, ref):
        if ref.company not in self.boards:
            raise RuntimeError("no such board")
        return [{"platform": self.platform, "token": ref.company, "job_id": f"{ref.company}-{i}", "title": t,
                 "company": ref.company, "location": "Remote", "url": "u", "apply_url": "a"}
                for i, t in enumerate(self.boards[ref.company])]

    def load_form(self, client, job):
        return {}

    def plan(self, form, job, profile, answer_fn):
        return [], []

    def apply(self, page, job, answers, dry_run, log):
        self.applied.append((job["token"], job["job_id"]))
        return {**ats.entry_for(job, answers), "status": "prepared", "submitted": False}


@pytest.fixture
def run(tmp_path, mocker, monkeypatch):
    from tests.unit.test_ats_sources import _Client
    monkeypatch.setenv("ATS_RESOLVER_ENABLED", "1")
    monkeypatch.setenv("ATS_RESOLVER_CACHE", str(tmp_path / "resolver.json"))
    monkeypatch.setattr(res, "BOARD_CACHE_PATHS", ())
    monkeypatch.setattr(res, "PROBE_GAP_S", 0)
    resume = tmp_path / "cv.pdf"
    resume.write_bytes(b"%PDF")
    mocker.patch.object(ats, "launch_browser")
    mocker.patch("playwright.sync_api.sync_playwright")
    mocker.patch.object(src, "SOURCES", {"himalayas": src.himalayas_source})
    # The captured Himalayas page lists DataAnnotation's "Game Developer" (contract).
    lever = _Adapter("lever", {"dataannotation": ["Game Developer", "Designer"]})
    adapters = {"lever": lever, "greenhouse": _Adapter("greenhouse", {})}

    def _run(**kw):
        args = dict(first_name="A", last_name="B", email="a@b.c", resume_path=str(resume),
                    sources="himalayas", ledger_path=str(tmp_path / "l.json"), client=_Client(),
                    adapters=adapters, max_applications=10)
        return ats.run_ats_apply(**{**args, **kw})
    _run.lever = lever
    return _run


def test_run_applies_to_a_resolved_board_lead(run):
    out = run(employment_types="contract")
    assert run.lever.applied == [("dataannotation", "dataannotation-0")]
    assert out["resolved_count"] == 1 and out["resolved"][0]["board"] == "lever:dataannotation"
    assert "Game Developer" not in {m["title"] for m in out["manual"]}


def test_resolved_jobs_are_still_filtered_by_keywords(run):
    out = run(keywords="python")                       # "Game Developer" doesn't match
    assert run.lever.applied == []
    assert out["resolved_count"] == 0                 # the keyword filter ran at the source


def test_resolver_can_be_switched_off(run, monkeypatch):
    out = run(resolve_employers=False)
    assert run.lever.applied == [] and "resolved_count" not in out
    monkeypatch.setenv("ATS_RESOLVER_ENABLED", "0")
    out = run()
    assert run.lever.applied == [] and "resolved_count" not in out
