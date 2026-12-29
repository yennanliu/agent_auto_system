"""Unit tests for the LinkedIn Easy Apply search helpers (no browser)."""
import urllib.request
from urllib.parse import parse_qs, urlparse

from src.jobapply.tools import linkedin_apply_tool as t
from src.jobapply.tools import linkedin_funnel


def test_search_url_uses_new_results_path_and_geo_id():
    url = t._search_url("Software Engineer", "Taiwan", 2, geo_id="104187078")
    u = urlparse(url)
    assert u.path == "/jobs/search-results/"
    q = parse_qs(u.query)
    assert q["geoId"] == ["104187078"]
    assert q["f_AL"] == ["true"]
    assert q["start"] == ["25"]


def test_search_url_remote_and_no_geo():
    q = parse_qs(urlparse(t._search_url("x", "", 1, remote=True)).query)
    assert "geoId" not in q
    assert q["f_WT"] == ["2"]


def test_search_url_job_types_sets_f_jt():
    q = parse_qs(urlparse(t._search_url("x", "", 1, job_types="P,C")).query)
    assert q["f_JT"] == ["P,C"]
    assert "f_JT" not in parse_qs(urlparse(t._search_url("x", "", 1)).query)


def test_job_type_codes_maps_aliases_and_dedupes():
    assert t.job_type_codes("part-time, Contract, freelancer") == ("P,C", [])
    assert t.job_type_codes(["full time", "intern", "temp"]) == ("F,I,T", [])
    assert t.job_type_codes("") == ("", [])
    codes, bad = t.job_type_codes("part-time, gardening")
    assert codes == "P" and bad == ["gardening"]


def test_unknown_job_type_refuses_before_any_browser(tmp_path):
    state = tmp_path / "s.json"
    state.write_text("{}")
    r = t.run_linkedin_apply(keywords="x", job_types="part-time, nope",
                             dry_run=False, state_path=str(state))
    assert "nope" in r["error"] and r["applied"] == []


def test_clean_title_strips_verified_suffix():
    assert t._clean_title("Automation Engineer (Verified job)") == "Automation Engineer"
    assert t._clean_title("  Backend Engineer ") == "Backend Engineer"


def test_resolve_geo_numeric_and_remote_need_no_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("network must not be called")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert t._resolve_geo_id("104187078") == ("104187078", "104187078")
    assert t._resolve_geo_id("Remote") == (None, "")
    assert t._resolve_geo_id("") == (None, "")


def test_resolve_geo_builtin_markets_skip_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("built-in markets must not hit the typeahead")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    # "UK" must be aliased (the typeahead maps it to Ukraine) to the built-in id.
    assert t._resolve_geo_id("UK") == ("101165590", "United Kingdom")
    assert t._resolve_geo_id("taiwan")[0] == "104187078"
    # Every alias target resolves offline.
    for alias in t._GEO_ALIASES.values():
        assert t._GEO_FALLBACK.get(alias.lower()), alias


def test_wants_geo():
    assert t._wants_geo("Taiwan")
    assert not t._wants_geo("")
    assert not t._wants_geo(" Remote ")
    assert not t._wants_geo("anywhere")


def test_resolve_geo_unknown_offline_warns(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    warnings: list = []
    assert t._resolve_geo_id("Atlantis", warnings=warnings) == (None, "")
    assert warnings and "Atlantis" in warnings[0]


def test_resolve_geo_uses_typeahead_first_hit(monkeypatch):
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'[{"id":"999","displayName":"Taichung, Taiwan"}]'
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Resp())
    assert t._resolve_geo_id("Taichung") == ("999", "Taichung, Taiwan")


class _FakeLoc:
    def __init__(self, vis): self._vis = vis
    def count(self): return len(self._vis)
    def nth(self, i): return type("E", (), {"is_visible": lambda _s: self._vis[i]})()


class _FakePage:
    """texts: [(text, visible)]"""
    def __init__(self, texts): self._texts = texts

    def get_by_text(self, text, exact=False):
        return _FakeLoc([v for t_, v in self._texts if text in t_])


def test_hit_daily_limit_detects_visible_dialog():
    limit = "You reached today’s Easy Apply limit"
    assert t._hit_daily_limit(_FakePage([(limit, True)]))
    # Visible copy after a hidden template copy still counts.
    assert t._hit_daily_limit(_FakePage([(limit, False), (limit, True)]))
    assert not t._hit_daily_limit(_FakePage([("Contact info", True)]))


def test_hit_daily_limit_ignores_hidden_text():
    assert not t._hit_daily_limit(_FakePage([("Easy Apply limit", False)]))


def test_easy_apply_selectors_cover_link_variant():
    # New job-view UI renders Easy Apply as <a aria-label="Easy Apply to this job">.
    assert any(s.startswith("a[aria-label*='Easy Apply']") for s in t._EASY_APPLY_SELECTORS)



class _Btn:
    def __init__(self, name):
        self.name = name

    def count(self):
        return 1

    def is_visible(self):
        return True  # like Playwright: visible even when occluded by the dialog


class _Scope:
    """Fake locator scope: ``buttons`` maps selector → button found inside it."""

    def __init__(self, buttons):
        self.buttons = buttons

    def locator(self, sel):
        scope = self

        class _Loc:
            @property
            def first(self):
                return scope.buttons.get(sel) or _Missing()
        return _Loc()


class _Missing:
    def count(self):
        return 0

    def is_visible(self):
        return False


class _ModalPage:
    """Page with a "Review" button behind the dialog and another inside it."""

    def __init__(self):
        self.modal = _Scope({"button:has-text('Review')": _Btn("inside")})
        self.page_wide = _Scope({"button:has-text('Review')": _Btn("behind")})

    def locator(self, sel):
        return self.modal if sel == t._MODAL_SELECTOR else self.page_wide.locator(sel)


def test_modal_buttons_are_scoped_to_the_dialog():
    """A "Review" button on the job page behind the <dialog> must not be picked
    (it can't be clicked — the dialog intercepts pointer events)."""
    page = _ModalPage()
    # Page-wide, the background button wins (the old bug) …
    assert linkedin_funnel._first_visible(page, ["button:has-text('Review')"]).name == "behind"
    # … the modal-scoped lookup picks the dialog's own footer button.
    assert t._modal_first_visible(page, ["button:has-text('Review')"]).name == "inside"
    assert t._modal_first_visible(page, ["button:has-text('Submit application')"]) is None


# ── posting JSON: employment type / apply method (no network) ─────────────────

_OFFSITE = {
    "data": {"$type": "com.linkedin.voyager.jobs.JobPosting", "jobState": "LISTED",
             "formattedLocation": "London, England, United Kingdom",
             "employmentStatus": "urn:li:fs_employmentStatus:CONTRACT",
             "formattedEmploymentStatus": "Contract",
             "applyMethod": {
                 "companyApplyUrl": "https://job-boards.eu.greenhouse.io/tavily/jobs/4936041101?gh_src=li",
                 "$type": "com.linkedin.voyager.jobs.OffsiteApply"}},
    "included": [],
}
_EASY = {
    "data": {"employmentStatus": "urn:li:fs_employmentStatus:FULL_TIME"},
    "included": [{"formattedEmploymentStatus": "Full-time",
                  "applyMethod": {"$type": "com.linkedin.voyager.jobs.ComplexOnsiteApply",
                                  "easyApplyUrl": "https://www.linkedin.com/x"}}],
}


def test_parse_job_posting_offsite_contract():
    p = t.parse_job_posting(_OFFSITE)
    assert p["employment_type"] == "contract" and p["employment_label"] == "Contract"
    assert p["easy_apply"] is False
    assert p["apply_url"].startswith("https://job-boards.eu.greenhouse.io/tavily/jobs/4936041101")
    assert p["closed"] is False and p["location"].startswith("London")


def test_parse_job_posting_easy_apply_from_text_and_included():
    import json
    p = t.parse_job_posting(json.dumps(_EASY))
    assert p["employment_type"] == "full_time" and p["employment_label"] == "Full-time"
    assert p["easy_apply"] is True and p["apply_url"] == ""


def test_parse_job_posting_closed_label_only_and_garbage():
    p = t.parse_job_posting({"jobState": "CLOSED", "formattedEmploymentStatus": "Part-time"})
    assert p["closed"] and p["employment_type"] == "part_time" and p["easy_apply"] is None
    for bad in ("not json", None, [], {"companyApplyUrl": None}):
        p = t.parse_job_posting(bad)
        assert p["employment_type"] == "" and p["easy_apply"] is None
    # Every LinkedIn status suffix maps onto a canonical type.
    for suffix in ("PART_TIME", "TEMPORARY", "INTERNSHIP", "VOLUNTEER"):
        p = t.parse_job_posting({"employmentStatus": f"urn:li:fs_employmentStatus:{suffix}"})
        assert p["employment_type"], suffix


def test_wanted_types_and_skip_reason():
    wanted = t.wanted_employment_types("part-time, freelance")
    assert wanted == {"part_time", "contract"}  # LinkedIn has no freelance type
    assert t.wanted_employment_types("") == set()
    ft = {"employment_type": "full_time", "employment_label": "Full-time"}
    assert t.job_type_skip_reason(ft, {"part_time", "contract"}, "contract, part-time") == \
        "job type Full-time not in contract, part-time"
    assert t.job_type_skip_reason({"employment_type": "contract"}, {"contract"}, "contract") == ""
    # Unknown type or no filter → keep (fail open).
    assert t.job_type_skip_reason({}, {"contract"}, "contract") == ""
    assert t.job_type_skip_reason(ft, set(), "") == ""


def test_external_entry_routes_ats_and_ats_boards():
    job = {"job_id": "1", "title": "AI Eng", "company": "Tavily", "url": "https://www.linkedin.com/jobs/view/1/"}
    e = t.external_entry(job, t.parse_job_posting(_OFFSITE))
    assert e["ats"] == "greenhouse" and e["ats_supported"] is True
    assert e["employment_type"] == "Contract" and e["linkedin_url"].endswith("/1/")
    wd = t.external_entry({**job, "job_id": "2"}, {
        "apply_url": "https://ngc.wd1.myworkdayjobs.com/en-US/Northrop_Grumman_External_Site/job/x_R1"})
    assert wd["ats"] == "workday" and wd["ats_supported"] is False
    other = t.external_entry({**job, "job_id": "3"}, {"apply_url": "https://careers.example.com/1"})
    assert other["ats"] == "" and other["ats_supported"] is False
    lever = t.external_entry({**job, "job_id": "4"}, {
        "apply_url": "https://jobs.lever.co/acme/0b5e7c1a-1234-4abc-8def-0123456789ab?a=1,2"})
    boards = t.ats_boards_string([e, wd, other, lever, e])
    assert boards.split(",") == [e["apply_url"], lever["apply_url"].replace(",", "%2C")]


def test_search_url_include_external_drops_easy_apply_filter():
    q = parse_qs(urlparse(t._search_url("x", "", 1, easy_apply_only=False)).query)
    assert "f_AL" not in q


# ── worldwide / blank location ────────────────────────────────────────────────

def test_worldwide_words_have_no_geo(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))
    for loc in ("Worldwide", "world wide", "Global", "anywhere", "", "92000000"):
        assert not t._wants_geo(loc), loc
        assert t._resolve_geo_id(loc) == (None, ""), loc
    assert "worldwide" not in t._GEO_FALLBACK


# ── run loop with a fake browser (no Playwright, no network) ──────────────────

class _RunPage:
    def __init__(self, landed): self.url = landed
    def goto(self, url, **_k): self.url = self.url or url
    def wait_for_timeout(self, _ms): pass
    def on(self, *_a): pass
    def remove_listener(self, *_a): pass


def _fake_run(monkeypatch, tmp_path, jobs, postings, *, landed="", outcome=None, **kw):
    import playwright.sync_api as sync_api

    class _Ctx:
        def new_page(self): return _RunPage(landed)

    class _Browser:
        def new_context(self, **_k): return _Ctx()
        def close(self): pass

    class _PW:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: _PW())
    monkeypatch.setattr(t, "_launch_browser", lambda _pw: _Browser())
    monkeypatch.setattr(t, "_looks_logged_out", lambda _p: False)
    pages = {1: jobs}
    monkeypatch.setattr(t, "_collect_page_jobs",
                        lambda page, term, loc, n, *a, **k: [dict(j) for j in pages.get(n, [])])
    opened: list[str] = []

    def apply(page, job, profile, dry_run, log, warnings):
        opened.append(job["job_id"])
        result = outcome(len(opened)) if callable(outcome) else outcome
        return {**job, "status": "prepared", "submitted": False, **(result or {})}
    monkeypatch.setattr(t, "_apply_to_job", apply)

    def posting_fn(_page, jid):
        p = postings[jid]
        if isinstance(p, Exception):
            raise p
        return t.parse_job_posting(p)

    state = tmp_path / "s.json"
    state.write_text("{}")
    logs: list[str] = []
    r = t.run_linkedin_apply(keywords="AI Engineer", location="United Kingdom",
                             state_path=str(state), posting_fn=posting_fn,
                             log=logs.append, max_pages=1, **kw)
    return r, opened, logs


def _job(jid, title="AI Engineer"):
    return {"job_id": jid, "url": f"https://www.linkedin.com/jobs/view/{jid}/",
            "title": title, "company": "Acme", "applied": False}


def test_run_skips_unwanted_job_type_and_fails_open(monkeypatch, tmp_path):
    jobs = [_job("1"), _job("2"), _job("3")]
    postings = {"1": _EASY, "2": _OFFSITE | {}, "3": RuntimeError("HTTP 403")}
    # Job 2 is a contract (wanted); job 1 full-time (skipped); job 3 lookup fails (kept).
    r, opened, logs = _fake_run(monkeypatch, tmp_path, jobs, postings,
                                landed="https://www.linkedin.com/jobs/search-results/?keywords=x&geoId=101165590",
                                job_types="part-time, contract", max_applications=5)
    reasons = {s["job_id"]: s["reason"] for s in r["skipped"]}
    assert reasons["1"] == "job type Full-time not in contract, part-time"
    assert opened == ["2", "3"]
    assert any("posting lookup failed" in w and "3" in w for w in r["warnings"])
    assert any("dropped the f_JT" in m for m in logs)
    assert "external" not in r  # include_external off → no external list


def test_run_include_external_lists_without_opening(monkeypatch, tmp_path):
    closed = {"data": {**_OFFSITE["data"], "jobState": "CLOSED"}}
    jobs = [_job("1"), _job("2"), _job("3")]
    postings = {"1": _EASY, "2": _OFFSITE, "3": closed}
    r, opened, _ = _fake_run(monkeypatch, tmp_path, jobs, postings,
                             include_external=True, max_applications=5)
    assert opened == ["1"]  # only the Easy Apply job enters the apply funnel
    assert [e["job_id"] for e in r["external"]] == ["2"]
    ext = r["external"][0]
    assert ext["ats"] == "greenhouse" and ext["ats_supported"]
    assert set(ext) == {"job_id", "title", "company", "location", "employment_type",
                        "linkedin_url", "apply_url", "ats", "ats_supported"}
    assert r["ats_boards"] == ext["apply_url"]
    assert {s["job_id"]: s["reason"] for s in r["skipped"]}["3"] == "job closed"
    assert r["external_count"] == 1 and "external-apply" in r["summary"]


def test_live_run_refuses_worldwide_dry_run_warns(monkeypatch, tmp_path):
    import playwright.sync_api as sync_api

    class _Ctx:
        def new_page(self): return _RunPage("")

    class _Browser:
        def new_context(self, **_k): return _Ctx()
        def close(self): pass

    class _PW:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: _PW())
    monkeypatch.setattr(t, "_launch_browser", lambda _pw: _Browser())
    monkeypatch.setattr(t, "_looks_logged_out", lambda _p: False)
    monkeypatch.setattr(t, "_collect_page_jobs", lambda *a, **k: [])
    state = tmp_path / "s.json"
    state.write_text("{}")
    r = t.run_linkedin_apply(keywords="x", location="Worldwide", dry_run=False,
                             state_path=str(state))
    assert "no working worldwide filter" in r["error"] and "Refusing" in r["error"]
    r = t.run_linkedin_apply(keywords="x", location="", dry_run=True, state_path=str(state))
    assert "error" not in r
    assert any("no working worldwide filter" in w for w in r["warnings"])


_OFFSITE_MANUAL = {"data": {**_OFFSITE["data"], "applyMethod": {
    "companyApplyUrl": "https://careers.example.com/jobs/42",
    "$type": "com.linkedin.voyager.jobs.OffsiteApply"}}, "included": []}


def test_run_external_only_never_opens_easy_apply(monkeypatch, tmp_path):
    jobs = [_job("1"), _job("2"), _job("3"), _job("4")]
    postings = {"1": _EASY, "2": _OFFSITE, "3": RuntimeError("HTTP 403"), "4": _OFFSITE_MANUAL}
    judged: list[str] = []

    def rel(title, _meta):
        judged.append(title)
        return True, ""
    r, opened, _ = _fake_run(monkeypatch, tmp_path, jobs, postings, external_only=True,
                             max_applications=5, relevance_fn=rel)
    assert opened == []  # no Easy Apply modal is ever opened
    assert r["external_only"] and r["include_external"]
    reasons = {s["job_id"]: s["reason"] for s in r["skipped"]}
    assert reasons["1"] == "Easy Apply job (external_only)"
    assert reasons["3"] == "apply method unknown (external_only)"
    assert [e["job_id"] for e in r["external"]] == ["2", "4"]
    assert len(judged) == 2  # the relevance judge only sees external jobs
    assert r["ats_boards"] == r["external"][0]["apply_url"]
    assert "prepared" not in r["summary"]


def test_run_external_only_budget_counts_ats_supported(monkeypatch, tmp_path):
    jobs = [_job("1"), _job("2"), _job("3"), _job("4")]
    postings = {"1": _OFFSITE_MANUAL, "2": _OFFSITE, "3": _OFFSITE, "4": _OFFSITE}
    r, _, _ = _fake_run(monkeypatch, tmp_path, jobs, postings, external_only=True,
                        max_applications=2)
    # The manual (unsupported) job doesn't count: stops after 2 supported ones.
    assert [e["job_id"] for e in r["external"]] == ["1", "2", "3"]
    assert r["jobs_found"] == 3


def test_external_only_unknown_apply_method_reason(monkeypatch, tmp_path):
    no_method = {"data": {"jobState": "LISTED", "formattedEmploymentStatus": "Full-time"},
                 "included": []}
    r, opened, _ = _fake_run(monkeypatch, tmp_path, [_job("1")], {"1": no_method},
                             external_only=True)
    assert t.parse_job_posting(no_method)["easy_apply"] is None
    assert opened == []
    assert r["skipped"][0]["reason"] == "apply method unknown (external_only)"


def test_external_entry_board_only_link_is_not_supported():
    job = _job("9")
    board = t.external_entry(job, {"apply_url": "https://jobs.lever.co/acme"})
    one = t.external_entry(job, {"apply_url": "https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000000"})
    assert board["ats"] == "lever" and board["ats_supported"] is False
    assert one["ats_supported"] is True
    assert t.ats_boards_string([board, one]) == one["apply_url"]
