"""Employer resolver (part 3 of doc/remote-boards-apply-design.md): board leads →
the same job on the employer's own ATS board. No network: boards are fakes."""
import datetime
import json

import pytest

from src.jobapply.core.board import BoardMissing
from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools import ats_resolver as res
from src.jobapply.tools import ats_sources as src
from src.jobapply.tools.ats_router import BoardRef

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
            raise BoardMissing(f"no such {ref.platform} board")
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


def test_save_cache_merges_with_what_another_run_wrote(tmp_path):
    path = tmp_path / "sub" / "resolver.json"
    res.save_cache(str(path), {"acme": {"platform": "lever", "at": "2026-12-01"}})
    res.save_cache(str(path), {"globex": {"platform": None, "at": "2026-12-02"}})
    data = json.loads(path.read_text())
    assert set(data) == {"acme", "globex"} and not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", ""])
def test_unreadable_cache_files_are_treated_as_empty(tmp_path, content):
    path = tmp_path / "resolver.json"
    path.write_text(content)
    assert res.load_cache(str(path)) == {}
    out = _resolve(tmp_path, [_lead("Acme", "Engineer")], _Boards({("lever", "acme"): ["Engineer"]}))
    assert [r["board"] for r in out["resolved"]] == ["lever:acme"]


@pytest.mark.parametrize("entry", [{"platform": "lever", "at": "yesterday"}, {"platform": "lever"},
                                   {"platform": None, "at": None}, {"platform": "lever", "at": 123},
                                   "lever", None])
def test_malformed_cache_entries_are_never_fresh(entry):
    assert res.cached(entry, TODAY) == (False, None)


def test_a_real_http_429_counts_as_a_throttle(tmp_path):
    import httpx
    req = httpx.Request("GET", "https://api.lever.co/v0/postings/acme")
    err = httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
    assert res._status(err) == 429

    def boards(adapter, client, ref):
        if ref.platform == "lever":
            raise err
        raise BoardMissing("no such board")
    out = _resolve(tmp_path, [_lead("Acme", "Engineer")], boards)
    assert out["resolved"] == [] and any("lever" in w for w in out["warnings"])
    # Not a plain miss: Lever is remembered as unasked, so a later run asks it again.
    assert out["cache"]["acme"]["unasked"] == ["lever"]


def test_leads_without_a_company_or_title_pass_through(tmp_path):
    boards = _Boards({("lever", "acme"): ["Engineer"]})
    leads = [_lead("", "Engineer"), _lead("Acme", ""), {"source": "himalayas", "url": "u"}]
    out = _resolve(tmp_path, leads, boards)
    assert out["resolved"] == [] and len(out["manual"]) == 3 and boards.calls == []


# ── inside run_ats_apply ─────────────────────────────────────────────────────

class _Adapter(ats.Adapter):
    def __init__(self, platform, boards):
        self.platform, self.label, self.boards, self.applied = platform, platform, boards, []

    location = "Remote"

    def discover(self, client, ref):
        if ref.company not in self.boards:
            raise BoardMissing("no such board")
        return [{"platform": self.platform, "token": ref.company, "job_id": f"{ref.company}-{i}", "title": t,
                 "company": ref.company, "location": self.location, "url": "u", "apply_url": "a"}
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


def test_a_resolved_lead_the_ats_listing_filters_out_goes_back_to_manual(run):
    # On Himalayas the job is remote; on the employer's Lever board it says New York.
    run.lever.location = "New York, NY"
    out = run(employment_types="contract", location="remote")
    assert run.lever.applied == [] and out["resolved_count"] == 0 and out["resolved"] == []
    back = next(m for m in out["manual"] if m["title"] == "Game Developer")
    assert "lever:dataannotation" in back["reason"] and back["source"] == "himalayas"


def test_a_failing_resolver_is_a_warning_not_a_failed_run(run, mocker):
    mocker.patch.object(ats, "find_employer_boards", side_effect=TypeError("bad cache"))
    out = run(employment_types="contract")
    assert "error" not in out and out["resolved_count"] == 0
    assert any("resolver: failed (bad cache)" in w for w in out["warnings"])
    assert "Game Developer" in {m["title"] for m in out["manual"]}


def test_each_company_probed_gets_a_log_line(tmp_path):
    lines = []
    _resolve(tmp_path, [_lead("Acme", "Engineer"), _lead("Globex", "Engineer")],
             _Boards({("lever", "acme"): ["Engineer"]}), log=lines.append)
    assert [ln for ln in lines if "looking up" in ln] == ["resolver: looking up Acme's ATS board",
                                                          "resolver: looking up Globex's ATS board"]


# --- HN posts: the employer's own careers page, then a role-checked name probe ---

def _hn(company, header, url):
    return {"source": "hn", "company": company, "title": header, "url": url,
            "source_url": "https://news.ycombinator.com/item?id=1", "email": ""}


def test_header_roles_keep_titles_and_drop_location_type_pay():
    h = ("Taskdesk | Software Engineer, Student Software Engineer (part-time), Open Source Developer "
         "Advocate (part-time) | REMOTE (US or anywhere) | Full-time and part-time | $76k-98k")
    assert res.header_roles(h) == ["software engineer", "student software engineer",
                                   "open source developer advocate"]
    assert res.header_roles("Enveritas (YC S18) | Backend Software Engineer | Remote (Global) | "
                            "https://enveritas.org/jobs/") == ["backend software engineer"]
    assert res.clean_company("Enveritas (YC S18, non-profit)") == "Enveritas"
    assert res.clean_company("Tether / Holepunch") == "Tether"


def test_careers_page_ats_links_resolve_an_hn_lead(tmp_path):
    page = ('<a href="https://jobs.ashbyhq.com/namespace/168f6c0b-a28c-4b04-9432-228a297aeedc">Platform Engineer</a>'
            '<a href="https://jobs.ashbyhq.com/namespace/18263589-98e1-46ff-a8c7-7a117f20cec4">Backend Engineer</a>'
            '<a href="https://example.com/privacy">Privacy policy</a>')
    lead = _hn("Namespace", "Namespace | SF / Zurich | REMOTE", "https://namespace.so/careers")
    boards = _Boards({})
    out = _resolve(tmp_path, [lead], boards, fetch=lambda url: page)
    assert {(r.platform, r.company, r.job_id) for r in out["refs"]} == {
        ("ashby", "namespace", "168f6c0b-a28c-4b04-9432-228a297aeedc"),
        ("ashby", "namespace", "18263589-98e1-46ff-a8c7-7a117f20cec4")}
    assert out["manual"] == [] and out["resolved"][0]["via"] == "careers page"
    assert boards.calls == []  # the page was enough: no name probe


def test_bot_walled_page_falls_back_to_a_role_checked_name_probe(tmp_path):
    lead = _hn("Enveritas (YC S18, non-profit)",
               "Enveritas (YC S18, non-profit) | Backend Software Engineer | Remote (Global) | "
               "https://enveritas.org/jobs/", "https://enveritas.org/jobs/")
    boards = _Boards({("greenhouse", "enveritas"): [
        "Backend Software Engineer - Python/Postgres [Remote / Global]", "Senior Impact Analyst"]})
    out = _resolve(tmp_path, [lead], boards, fetch=lambda url: None)   # 403
    assert out["refs"] == [BoardRef("greenhouse", "enveritas")]     # board-level: the funnel filters
    assert out["manual"] == [] and out["resolved"][0]["via"] == "name + role"


def test_name_probe_without_the_posted_role_stays_manual(tmp_path):
    # Same token, different company (or the role isn't there): never trusted.
    lead = _hn("Acme", "Acme | Backend Software Engineer | Remote", "https://acme.example/jobs")
    boards = _Boards({("greenhouse", "acme"): ["Account Executive", "Nurse Practitioner"]})
    out = _resolve(tmp_path, [lead], boards, fetch=lambda url: "<p>no ats here</p>")
    assert out["refs"] == [] and out["manual"] == [lead]


def test_unresolve_keeps_a_board_ref_when_any_job_on_the_board_was_picked():
    ref = BoardRef("greenhouse", "enveritas")
    lead = _hn("Enveritas", "Enveritas | Backend Software Engineer", "https://enveritas.org/jobs/")
    base = {"resolved": [{"board": "greenhouse:enveritas", "job_id": ""}], "resolved_count": 1}
    picked = [{"platform": "greenhouse", "token": "enveritas", "job_id": "4006514008"}]
    assert ats._unresolve({ref: lead}, picked, [], base) == []
    back = ats._unresolve({ref: lead}, [], [], dict(base))
    assert len(back) == 1 and back[0]["company"] == "Enveritas"


def test_a_generic_two_word_role_only_counts_as_the_whole_title(tmp_path):
    # Live: HN "CORTEX" (cortex-labs.ai) vs Greenhouse "cortex" (another company).
    lead = _hn("CORTEX", "CORTEX | REMOTE (UK) | Staff Engineer, Software Engineer, Product Engineer",
               "https://www.cortex-labs.ai/careers")
    boards = _Boards({("greenhouse", "cortex"): ["Lead Software Engineer, Backend", "Engineering Manager"]})
    out = _resolve(tmp_path, [lead], boards, fetch=lambda url: None)
    assert out["refs"] == [] and out["manual"] == [lead]
    boards = _Boards({("greenhouse", "cortex"): ["Software Engineer", "Engineering Manager"]})
    assert _resolve(tmp_path, [lead], boards, fetch=lambda url: None)["refs"] == [BoardRef("greenhouse", "cortex")]
    # Three words or more may sit inside a longer title; brackets are ignored.
    ojin = _hn("Ojin", "Ojin | Staff Platform Engineer | HYBRID (Berlin) or REMOTE", "https://ojin.ai")
    boards = _Boards({("greenhouse", "ojin"): ["Staff Platform Engineer (m/f/d)"]})
    assert _resolve(tmp_path, [ojin], boards, fetch=lambda url: None)["refs"] == [BoardRef("greenhouse", "ojin")]
