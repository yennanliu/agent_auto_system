"""Discovery sources (Phase 2): HN "Who is hiring?", Remote OK, Remotive,
We Work Remotely — and how their jobs flow into run_ats_apply.

Fixtures are trimmed REAL responses (tests/fixtures/ats/), with every e-mail
address rewritten to @example.com. No network.
"""
import json
from pathlib import Path

import pytest

from src.jobapply.core.board import BoardMissing
from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools import ats_sources as src
from src.jobapply.tools.ats_router import BoardRef

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
# Working Nomads /job/go/<id> → Location, as answered live (Dec 2026).
WN_REDIRECTS = {
    "2087212": "https://lemon.io/for-developers/?utm_source=workingnomads",
    "2087194": "https://lemon.io/for-developers/?utm_source=workingnomads",
    "2087124": "https://lemon.io/for-developers/?utm_source=workingnomads",
    "2065529": "https://www.workingnomads.com/job/confirm-location/personalized-internet-assessor",
    "2086785": "https://www.workingnomads.com/job/confirm-location/personalized-internet-assessor-2",
    "2086726": "https://career.proxify.io/apply?utm_source=workingnomads",
}


class _Resp:
    def __init__(self, data=None, text="", status=200, headers=None):
        self._data, self.text, self.status_code = data, text, status
        self.headers = headers or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _load(name):
    text = (FIX / name).read_text(encoding="utf-8")
    return json.loads(text) if name.endswith(".json") else text


class _Client:
    """Serves the captured source responses; records requests."""
    def __init__(self, overrides=None):
        self.calls = []
        self.overrides = overrides or {}

    def get(self, url, params=None, **_kw):
        self.calls.append((url, params))
        for key, resp in self.overrides.items():
            if key in url:
                return resp
        if "search_by_date" in url:
            return _Resp(_load("hn_search.json"))
        if "/items/" in url:
            return _Resp(_load("hn_thread.json"))
        if "remoteok.com" in url:
            return _Resp(_load("remoteok.json"))
        if "remotive.com" in url:
            return _Resp(_load("remotive.json"))
        if "weworkremotely.com" in url:
            return _Resp(text=_load("weworkremotely.rss"))
        if "himalayas.app" in url:
            return _Resp(_load("himalayas_search.json"))
        if "jobicy.com" in url:
            return _Resp(_load("jobicy_jobs.json"))
        if "arbeitnow.com" in url:
            return _Resp(_load("arbeitnow_page1.json"))
        if "workingnomads.com/api/" in url:
            return _Resp(_load("workingnomads.json"))
        if "workingnomads.com/job/go/" in url:                 # where each apply link went, live
            target = WN_REDIRECTS.get(url.rstrip("/").rsplit("/", 1)[-1])
            return _Resp(status=302, headers={"location": target}) if target else _Resp(status=404)
        return _Resp({}, status=404)

    def post(self, url, json=None):
        return _Resp({}, status=404)

    def close(self):
        pass


# ── parsing helpers ──────────────────────────────────────────────────────────

def test_emails_handle_obfuscation_and_sentence_ends():
    text = ("mail jobs [at] acme [dot] com or hr@acme.io.Apply now; ceo at acme dot co; "
            "x@mail.acme.co.uk, logo@2x.png")
    assert src._emails(text) == ["jobs@acme.com", "hr@acme.io", "ceo@acme.co", "x@mail.acme.co.uk"]


def test_emails_keep_valid_upper_case_domains():
    assert src._emails("Write to JOBS@ACME.CO.UK today") == ["jobs@acme.co.uk"]
    assert src._emails("hr@Mail.Acme.Com") == ["hr@mail.acme.com"]
    assert src._emails("hr@acme.io.Apply now") == ["hr@acme.io"]


def test_emails_do_not_join_across_paragraphs():
    assert src._emails(src._text("Email jobs@acme.com.<p>Application tips below")) == ["jobs@acme.com"]


def test_route_keeps_specific_jobs_over_the_bare_board():
    refs, other = src._route([
        "https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111",
        "https://jobs.lever.co/acme",
        "https://jobs.ashbyhq.com/beta",
        "https://acme.com/careers",
        "https://acme.wd1.myworkdayjobs.com/x",     # Workday: routed (listed for manual apply)
        "https://www.icims.com/jobs/1",             # unsupported → kept as a manual link
    ])
    assert refs == [BoardRef("lever", "acme", "11111111-1111-1111-1111-111111111111"),
                    BoardRef("ashby", "beta"), BoardRef("workday", "acme.wd1/x")]
    assert other == ["https://acme.com/careers", "https://www.icims.com/jobs/1"]


def test_careers_link_prefers_a_jobs_page():
    links = ["https://arxiv.org/abs/1", "https://acme.com/careers/eng", "https://news.ycombinator.com/x"]
    assert src._careers_link(links) == "https://acme.com/careers/eng"
    assert src._careers_link(["https://acme.com"]) == "https://acme.com"
    assert src._careers_link([]) == ""


def test_parse_hn_post_reads_the_pipe_header():
    p = src.parse_hn_post({"id": 7, "text": "Acme | Backend Engineer | REMOTE (EU)<p>We build "
                                            "<a href=\"https://jobs.lever.co/acme\">things</a>."})
    assert p["company"] == "Acme" and p["header"].startswith("Acme | Backend Engineer")
    assert p["links"] == ["https://jobs.lever.co/acme"]


# ── HN "Who is hiring?" on the captured thread ───────────────────────────────

def test_hn_finds_latest_thread_and_routes_ats_links():
    client = _Client()
    out = src.hn_source(client, [], [], log=lambda _m: None)
    assert client.calls[0][1]["tags"] == "story,author_whoishiring"
    assert any(r.platform == "ashby" for r in out["refs"])
    assert any(r.platform == "lever" and r.job_id for r in out["refs"])
    # A post that links specific Lever jobs does not also add the whole board.
    lever = [r for r in out["refs"] if r.platform == "lever"]
    assert all(r.job_id for r in lever)


def test_hn_manual_leads_link_back_and_skip_retracted_posts():
    out = src.hn_source(_Client(), [], [], log=lambda _m: None)
    assert out["manual"], "careers-page / e-mail posts become manual leads"
    for m in out["manual"]:
        assert m["source"] == "hn" and m["source_url"].startswith("https://news.ycombinator.com/item?id=")
        assert m["url"] or m["email"]
        assert "@" not in m["email"] or m["email"].endswith("example.com") or ", " in m["email"]
    # "UPDATE (Nov 13): We're no longer taking applications" is not a lead.
    assert not any("no longer" in m["title"].lower() for m in out["manual"])


def test_hn_keyword_and_location_filters_apply_to_the_post():
    everything = src.hn_source(_Client(), [], [], log=lambda _m: None)
    narrowed = src.hn_source(_Client(), ["engineer"], ["remote"], log=lambda _m: None)
    assert len(narrowed["refs"]) + len(narrowed["manual"]) < len(everything["refs"]) + len(everything["manual"])
    none = src.hn_source(_Client(), ["zzz-no-such-role"], [], log=lambda _m: None)
    assert none["refs"] == [] and none["manual"] == []


def test_hn_without_a_thread_raises():
    client = _Client({"search_by_date": _Resp({"hits": [{"objectID": "1", "title": "Ask HN: Who wants to be hired?"}]})})
    with pytest.raises(RuntimeError, match="Who is hiring"):
        src.hn_source(client, [], [])


# ── remote boards ────────────────────────────────────────────────────────────

def test_remoteok_lists_listings_and_ignores_a_policy_footer_link():
    """The fixture's only ATS link is Penumbra's "AAP Policy Statement" footer — a
    *different* Lever posting. It must not become the Clinical Data Manager
    listing's application target; the listing stays a manual lead."""
    out = src.remoteok_source(_Client(), [], [], log=lambda _m: None)
    assert out["refs"] == []
    titles = [m["title"] for m in out["manual"]]
    assert "Clinical Data Manager" in titles
    assert all(m["url"].lower().startswith("https://remoteok.com/") for m in out["manual"])
    assert all("Remote OK" in m["reason"] for m in out["manual"])          # credited, as its terms ask


@pytest.mark.parametrize("html_text,expected", [
    ("<p>Apply: <a href='https://jobs.ashbyhq.com/acme/11111111-1111-1111-1111-111111111111'>here</a></p>",
     ["https://jobs.ashbyhq.com/acme/11111111-1111-1111-1111-111111111111"]),          # single quotes
    ('Apply <a href="https://jobs.lever.co/acme">at Lever</a>', ["https://jobs.lever.co/acme"]),
    ('please see <a href="https://jobs.lever.co/acme/x">Our AAP Policy Statement</a>', []),
    ('We are an equal opportunity employer, see <a href="https://acme.com/eeo">this</a>', []),
    ("Privacy notice: https://boards.greenhouse.io/acme/jobs/1", []),
    ("Apply here: https://boards.greenhouse.io/acme/jobs/1", ["https://boards.greenhouse.io/acme/jobs/1"]),
])
def test_links_quote_styles_and_boilerplate(html_text, expected):
    assert src._links(html_text) == expected


def test_board_listing_routes_only_a_link_presented_as_how_to_apply():
    promo = {"title": "Staff DevOps Engineer", "company": "Bloomreach", "location": "Remote",
             "url": "https://weworkremotely.com/remote-jobs/x",
             "html": "Not a fit? take a look at the Senior DevOps position - Czechia: "
                     "https://job-boards.greenhouse.io/bloomreach/jobs/8329244"}
    apply = {**promo, "url": "https://weworkremotely.com/remote-jobs/y",
             "html": "To apply: <a href='https://job-boards.greenhouse.io/bloomreach/jobs/1'>here</a>"}
    out = src._board_jobs("weworkremotely", "We Work Remotely", [promo, apply], [], [], lambda _m: None)
    assert out["refs"] == [BoardRef("greenhouse", "bloomreach", "1")]
    assert [m["url"] for m in out["manual"]] == ["https://weworkremotely.com/remote-jobs/x"]


def test_remotive_searches_every_keyword_alternative():
    client = _Client()
    out = src.remotive_source(client, ["python", "designer"], [], log=lambda _m: None)
    assert [c[1] for c in client.calls] == [{"search": "python"}, {"search": "designer"}]
    urls = [m["url"] for m in out["manual"]]
    assert len(urls) == len(set(urls))                                     # merged, deduped
    many = _Client()
    out = src.remotive_source(many, [f"k{i}" for i in range(7)], [], log=lambda _m: None)
    assert len(many.calls) == 5 and any("first 5 keywords" in w for w in out["warnings"])
    client = _Client()
    out = src.remotive_source(client, ["engineer"], [], log=lambda _m: None)
    assert client.calls[0][1] == {"search": "engineer"}
    # The captured Lemon.io link has no "apply" context: kept as a manual lead.
    out_all = src.remotive_source(_Client(), [], [], log=lambda _m: None)
    assert out_all["refs"] == [] and any("Lemon" in m["company"] for m in out_all["manual"])
    assert all(m["source"] == "remotive" for m in out["manual"])


def test_weworkremotely_parses_rss_and_survives_a_dead_feed():
    jobs = src.parse_wwr_feed(_load("weworkremotely.rss"))
    assert jobs and all(j["url"].startswith("https://weworkremotely.com/") for j in jobs)
    assert jobs[0]["company"] and jobs[0]["title"]                        # "Company: Role" split
    dead = _Client({"remote-devops-sysadmin-jobs.rss": _Resp(status=503)})
    out = src.weworkremotely_source(dead, [], [], log=lambda _m: None)
    assert any("unavailable" in w for w in out["warnings"])
    assert len(out["manual"]) == len(jobs)                                 # same items in every feed: deduped


def test_collect_merges_dedupes_and_reports_unknown_or_failing_sources():
    failing = _Client({"remotive.com": _Resp(status=500)})
    out = src.collect(failing, ["HN", "remote ok", "remotive", "wwr", "monster"], [], [],
                      log=lambda _m: None)
    assert any("unknown source 'monster'" in w for w in out["warnings"])
    assert any(w.startswith("remotive: source unavailable") for w in out["warnings"])
    assert len(out["refs"]) == len(set(out["refs"]))
    keys = [(m.get("url") or m.get("email"), m["title"].lower()) for m in out["manual"]]
    assert len(keys) == len(set(keys)) and all(m["status"] == "manual" for m in out["manual"])


def test_resolve_sources_aliases():
    assert src.resolve_sources(["Hacker News", "wwr", "remote-ok", "x"]) == (
        ["hn", "weworkremotely", "remoteok"], ["x"])
    assert src.resolve_sources(["Himalayas", "jobicy", "Arbeit Now"]) == (
        ["himalayas", "jobicy", "arbeitnow"], [])


# ── Himalayas / Jobicy / Arbeitnow (captured Dec 2026) ───────────────────────

def _no_log(_m):
    pass


def test_himalayas_parses_type_scope_and_marks_unrestricted_jobs_worldwide():
    jobs = {j["title"]: j for j in src.parse_himalayas_jobs(_load("himalayas_search.json"))}
    game = jobs["Game Developer"]
    assert game["job_types"] == ["Contractor"] and game["company_slug"] == "dataannotation"
    assert "Canada" in game["remote_scope"] and game["location"].startswith("Remote (Australia, Canada")
    assert jobs["Fractional CTO"]["job_types"] == ["Part Time"]
    # An empty locationRestrictions list is Himalayas' "hire from anywhere".
    assert jobs["Python developer"]["remote_scope"] == ["Worldwide"]
    assert jobs["Python developer"]["location"] == "Remote (Worldwide)"
    assert all(j["url"].startswith("https://himalayas.app/companies/") for j in jobs.values())


def test_himalayas_source_searches_each_keyword_and_keeps_type_on_the_lead():
    client = _Client()
    out = src.himalayas_source(client, ["developer", "cto"], [], log=_no_log)
    # One page per keyword: a short page (< 20) means there is no next page.
    assert [p for _u, p in client.calls] == [{"q": "developer", "page": 1}, {"q": "cto", "page": 1}]
    leads = {m["title"]: m for m in out["manual"]}
    assert set(leads) == {"Game Developer", "Fractional CTO", "Senior Python developer", "Python developer"}
    assert leads["Fractional CTO"]["job_types"] == ["Part Time"]
    assert leads["Fractional CTO"]["remote_scope"] == ["Philippines"]
    assert leads["Game Developer"]["company_slug"] == "dataannotation"
    assert all(m["source"] == "himalayas" and m["source_url"] == m["url"] for m in out["manual"])
    assert out["refs"] == [] and out["warnings"] == []


def test_himalayas_location_filter_reads_the_hire_countries():
    out = src.himalayas_source(_Client(), [], ["taiwan"], log=_no_log)
    assert [m["title"] for m in out["manual"]] == ["Full Stack Engineer (China)"]
    out = src.himalayas_source(_Client(), [], ["worldwide"], log=_no_log)
    assert {m["title"] for m in out["manual"]} == {"Senior Python developer", "Python developer"}


def test_himalayas_pages_until_a_short_page_and_caps_keywords():
    full = {"jobs": [{"title": f"Engineer {i}", "guid": f"https://himalayas.app/j/{i}"} for i in range(20)]}
    client = _Client({"himalayas.app": _Resp(full)})
    out = src.himalayas_source(client, [], [], log=_no_log)
    assert [p for _u, p in client.calls] == [{"page": 1}, {"page": 2}]      # max 2 pages
    assert len(out["manual"]) == 20                                          # same page twice: deduped
    many = src.himalayas_source(_Client(), [f"k{i}" for i in range(7)], [], log=_no_log)
    assert many["warnings"] == ["himalayas: searched only the first 5 keywords"]


def test_jobicy_parses_type_and_splits_the_geo_list():
    jobs = {j["title"]: j for j in src.parse_jobicy_jobs(_load("jobicy_jobs.json"))}
    assert jobs["Senior GTM Engineer"]["job_types"] == ["Contract"]
    intern = jobs["Community Intern (Reedsy Learning)"]
    assert intern["remote_scope"] == ["Canada", "France", "Netherlands", "Spain", "UK", "USA"]
    assert intern["location"] == "Remote (Canada, France, Netherlands, Spain, UK, USA)"
    assert intern["company_slug"] == "reedsy"


def test_jobicy_source_sends_one_tag_per_keyword():
    client = _Client()
    out = src.jobicy_source(client, ["engineer"], [], log=_no_log)
    assert client.calls == [(src._JOBICY, {"count": 50, "tag": "engineer"})]
    titles = {m["title"] for m in out["manual"]}
    assert {"Senior GTM Engineer", "Staff Corporate IT Engineer"} <= titles
    assert all(m["url"].startswith("https://jobicy.com/jobs/") for m in out["manual"])
    browse = _Client()
    src.jobicy_source(browse, [], [], log=_no_log)
    assert browse.calls == [(src._JOBICY, {"count": 50})]


def test_arbeitnow_never_calls_an_onsite_job_remote():
    jobs = {j["title"]: j for j in src.parse_arbeitnow_jobs(_load("arbeitnow_page1.json"))}
    assert jobs["Customer Incident Response Manager"]["location"] == "Remote"
    assert jobs["Strategic Account Manager Public Sector (m/w/d)"]["location"] == "Remote"   # "Homeoffice"
    onsite = jobs["Security Consulting Architect (Public sector)"]                         # empty location
    assert onsite["location"] == "Germany" and onsite["remote_scope"] == []
    assert jobs["Sachbearbeiter Schadenmanagement (m/w/d)"]["location"] == "Berlin HQ"
    assert jobs["Werkstudent Influencer Marketing (m/w/d)"]["job_types"] == ["Student college",
                                                                           "parttime fixed term"]
    out = src.arbeitnow_source(_Client(), [], ["remote"], log=_no_log)
    assert {m["title"] for m in out["manual"]} == {"Customer Incident Response Manager",
                                                   "Strategic Account Manager Public Sector (m/w/d)"}


def test_arbeitnow_reads_two_pages_and_does_not_route_a_footer_ats_link():
    client = _Client()
    out = src.arbeitnow_source(client, [], [], log=_no_log)
    assert [p for _u, p in client.calls] == [{"page": 1}, {"page": 2}]
    assert len(out["manual"]) == 7                                           # page 2 repeated: deduped
    # Caseware's only Lever link sits in an anti-fraud footer, not an apply line.
    assert out["refs"] == []
    assert any(m["company"] == "Caseware" for m in out["manual"])
    last = {**_load("arbeitnow_page1.json"), "links": {"next": None}}
    one = _Client({"arbeitnow.com": _Resp(last)})
    src.arbeitnow_source(one, [], [], log=_no_log)
    assert len(one.calls) == 1


def test_new_boards_route_an_apply_link_in_the_listing_text():
    data = {"jobs": [{"title": "Backend Engineer", "companyName": "Acme", "guid": "https://himalayas.app/x",
                      "employmentType": "Contractor",
                      "description": 'To apply, <a href="https://jobs.lever.co/acme/'
                                     '11111111-1111-1111-1111-111111111111">click here</a>.'}]}
    out = src.himalayas_source(_Client({"himalayas.app": _Resp(data)}), [], [], log=_no_log)
    assert out["refs"] == [BoardRef("lever", "acme", "11111111-1111-1111-1111-111111111111")]
    assert out["manual"] == []


def test_collect_runs_the_new_sources_together():
    out = src.collect(_Client(), ["himalayas", "jobicy", "arbeitnow"], [], [], log=_no_log)
    assert {m["source"] for m in out["manual"]} == {"himalayas", "jobicy", "arbeitnow"}
    assert out["warnings"] == []


def test_himalayas_browse_without_keywords_and_skips_listings_without_a_link():
    data = {"jobs": [{"title": "No link at all", "companyName": "Ghost"},
                     {"title": "Only an apply link", "companyName": "Acme",
                      "applicationLink": "https://himalayas.app/companies/acme/jobs/x?utm_source=api"}]}
    client = _Client({"himalayas.app": _Resp(data)})
    out = src.himalayas_source(client, [], [], log=_no_log)
    assert [p for _u, p in client.calls] == [{"page": 1}]                     # browse, one short page
    assert [m["url"] for m in out["manual"]] == ["https://himalayas.app/companies/acme/jobs/x?utm_source=api"]
    assert out["manual"][0]["remote_scope"] == ["Worldwide"]
    assert "job_types" not in out["manual"][0]                               # no type stated: not invented


def test_jobicy_accepts_a_string_type_and_unescapes_html_entities():
    data = {"jobs": [{"url": "https://jobicy.com/jobs/1", "jobTitle": "R&amp;D Engineer",
                      "companyName": "Smith &amp; Co", "jobType": "Contract", "jobGeo": "Anywhere"}]}
    (job,) = src.parse_jobicy_jobs(data)
    assert job["title"] == "R&D Engineer" and job["company"] == "Smith & Co"
    assert job["job_types"] == ["Contract"] and job["remote_scope"] == ["Anywhere"]
    assert src.parse_jobicy_jobs({}) == [] and src.parse_jobicy_jobs({"jobs": [{"jobTitle": "x"}]}) == []


def test_arbeitnow_remote_job_with_a_city_shows_it_but_states_no_scope():
    data = {"data": [{"url": "https://www.arbeitnow.com/jobs/a", "title": "Dev", "company_name": "A",
                      "remote": True, "location": "Berlin"}], "links": {"next": None}}
    (job,) = src.parse_arbeitnow_jobs(data)
    # The city is the office, not a hire region: shown, but no scope.
    assert job["location"] == "Remote (Berlin)" and job["remote_scope"] == []
    assert src.parse_arbeitnow_jobs({"data": None}) == []


def test_a_failing_new_source_is_a_warning_not_an_error():
    out = src.collect(_Client({"jobicy.com": _Resp(status=503)}), ["himalayas", "jobicy"], [], [],
                      log=_no_log)
    assert any(w.startswith("jobicy: source unavailable") for w in out["warnings"])
    assert {m["source"] for m in out["manual"]} == {"himalayas"}


def test_every_source_is_documented_in_the_form_and_smoke_checked():
    """The spec's help text and the live smoke script name only real sources,
    and every new board is in both."""
    import importlib.util
    from pathlib import Path as _P

    from src.automation.spec import REGISTRY
    help_text = next(f for f in REGISTRY["ats_apply"].fields if f.name == "sources").help
    for name in ("himalayas", "jobicy", "arbeitnow"):
        assert name in help_text
    path = _P(__file__).resolve().parents[2] / "scripts" / "ats_live_smoke.py"
    spec = importlib.util.spec_from_file_location("ats_live_smoke", path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    known, unknown = src.resolve_sources(list(smoke.DEFAULT_SOURCES))
    assert unknown == [] and {"himalayas", "jobicy", "arbeitnow"} <= set(known)


# ── into run_ats_apply ───────────────────────────────────────────────────────

EXPLICIT = "11111111-1111-1111-1111-111111111111"
BOARDS = {  # like the real adapters: discover() always lists the whole board
    "acme": [("job-1", "Backend Engineer"), ("job-2", "Backend Engineer"), (EXPLICIT, "Backend Engineer")],
    "beta": [("a", "Backend Engineer"), ("b", "Sales Lead")],
}


class _Adapter(ats.Adapter):
    """Lists a fixed board; records discoveries and applications."""
    def __init__(self, platform):
        self.platform, self.label, self.applied, self.discovered = platform, platform, [], []

    def discover(self, client, ref):
        self.discovered.append(ref.company)
        return [{"platform": self.platform, "token": ref.company, "job_id": i, "title": t,
                 "company": ref.company, "location": "Remote", "url": "u", "apply_url": "a"}
                for i, t in BOARDS[ref.company]]

    def load_form(self, client, job):
        return {}

    def plan(self, form, job, profile, answer_fn):
        return [], []

    def apply(self, page, job, answers, dry_run, log):
        self.applied.append((job["token"], job["job_id"]))
        return {**ats.entry_for(job, answers), "status": "prepared", "submitted": False}


@pytest.fixture
def run(tmp_path, mocker):
    resume = tmp_path / "cv.pdf"
    resume.write_bytes(b"%PDF")
    mocker.patch.object(ats, "launch_browser")
    mocker.patch("playwright.sync_api.sync_playwright")
    mocker.patch.object(src, "SOURCES", {
        "hn": lambda client, kw, loc, log: {
            "refs": [BoardRef("lever", "acme", "job-1"), BoardRef("lever", "acme", "job-2"),
                     BoardRef("ashby", "beta")],
            "manual": [{"source": "hn", "company": "Gamma", "title": "Gamma | Eng", "url": "https://gamma.io/jobs",
                        "email": "", "source_url": "https://news.ycombinator.com/item?id=1", "reason": "r"}],
            "warnings": []},
        "remoteok": lambda client, kw, loc, log: {"refs": [], "manual": [], "warnings": ["remoteok: x"]},
    })
    adapters = {"lever": _Adapter("lever"), "ashby": _Adapter("ashby")}

    def _run(**kw):
        args = dict(first_name="A", last_name="B", email="a@b.c", resume_path=str(resume),
                    ledger_path=str(tmp_path / "l.json"), client=_Client(), adapters=adapters,
                    max_applications=10)
        return ats.run_ats_apply(**{**args, **kw})
    _run.adapters = adapters
    return _run


def test_sources_feed_the_adapters_and_return_manual_leads(run):
    out = run(sources="hn, remoteok", keywords="engineer")
    lever, ashby = run.adapters["lever"], run.adapters["ashby"]
    assert sorted(lever.applied) == [("acme", "job-1"), ("acme", "job-2")]
    assert lever.discovered == ["acme"]                       # one listing for two job links
    assert ashby.applied == [("beta", "a")]                   # board ref, "Sales Lead" filtered out
    assert [m["company"] for m in out["manual"]] == ["Gamma"]
    assert out["manual_count"] == 1 and "remoteok: x" in out["warnings"]
    assert "found via hn, remoteok" in out["summary"]


def test_sourced_job_links_are_still_filtered(run):
    run(sources="hn", keywords="sales")
    assert run.adapters["lever"].applied == []                # job-1/2 are "Backend Engineer"
    assert run.adapters["ashby"].applied == [("beta", "b")]


def test_pasted_job_links_still_bypass_filters(run):
    run(boards=f"lever:acme/{EXPLICIT}", keywords="sales")      # a "Backend Engineer" job
    assert run.adapters["lever"].applied == [("acme", EXPLICIT)]


def test_jobs_interleave_by_board_not_by_link(run, mocker):
    """Three HN links into one board and one into another: with a cap of 2 the
    second board still gets a turn."""
    mocker.patch.object(src, "SOURCES", {"hn": lambda c, kw, loc, log: {
        "refs": [BoardRef("lever", "acme", "job-1"), BoardRef("lever", "acme", "job-2"),
                 BoardRef("lever", "acme", EXPLICIT), BoardRef("ashby", "beta")],
        "manual": [], "warnings": []}})
    run(sources="hn", keywords="engineer", max_applications=2)
    assert run.adapters["lever"].applied == [("acme", "job-1")]
    assert run.adapters["ashby"].applied == [("beta", "a")]


def test_case_sensitive_board_tokens_are_listed_separately(run, mocker):
    calls = []

    def discover(client, ref):
        calls.append(ref.company)
        if ref.company == "beta":
            raise BoardMissing("no such board")
        return [{"platform": "ashby", "token": ref.company, "job_id": "a", "title": "Backend Engineer",
                 "company": ref.company, "location": "Remote", "url": "u", "apply_url": "a"}]
    mocker.patch.object(run.adapters["ashby"], "discover", side_effect=discover)
    out = run(boards="ashby:beta, ashby:Beta", keywords="engineer")
    assert calls == ["beta", "Beta"] and out["jobs_found"] == 1


def test_board_and_source_refs_are_deduped(run):
    run(boards="https://jobs.ashbyhq.com/beta", sources="hn", keywords="engineer")
    assert run.adapters["ashby"].discovered == ["beta"]


def test_sources_only_with_no_ats_jobs_still_returns_leads_without_a_resume(run, mocker):
    mocker.patch.object(src, "SOURCES", {"hn": lambda c, kw, loc, log: {
        "refs": [], "manual": [{"source": "hn", "company": "G", "title": "t", "url": "https://g.io/jobs",
                                "email": "", "source_url": "s", "reason": "r"}], "warnings": []}})
    out = run(sources="hn", resume_path="/nope.pdf")
    assert "error" not in out and out["manual_count"] == 1 and out["jobs_found"] == 0
    assert "1 lead(s) listed for manual apply" in out["summary"]


def test_needs_boards_or_sources(run):
    out = run(boards="", sources="")
    assert "No usable boards or sources" in out["error"]


def test_flow_accepts_sources_without_boards(mocker):
    from src.jobapply.flows.ats_apply_flow import ATSApplyFlow
    runner = mocker.patch("src.jobapply.flows.ats_apply_flow.run_ats_apply",
                          return_value={"applied": [], "jobs_found": 0})
    mocker.patch("src.jobapply.flows.ats_apply_flow.append_log")
    ATSApplyFlow().kickoff(inputs={"sources": "hn", "first_name": "a", "last_name": "b", "email": "c"})
    assert runner.call_args.kwargs["sources"] == "hn" and runner.call_args.kwargs["boards"] == ""


# ── Seek / JobStreet (search-only sources) ───────────────────────────────────

def test_parse_seek_jobs_adds_the_country_and_links_back():
    jobs = src.parse_seek_jobs(_load("jobstreet_sg.json"), "https://sg.jobstreet.com", "Singapore")
    assert len(jobs) == 5
    assert all(j["url"].startswith("https://sg.jobstreet.com/job/") for j in jobs)
    # "Central Region" alone would fail a "Singapore" location filter.
    assert jobs[0]["location"] == "Central Region, Singapore"
    assert all("Singapore" in j["location"] for j in jobs)
    assert jobs[3]["company"] == "Horizon Software Pte Ltd"                 # no companyName → advertiser


class _SeekClient:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        return _Resp(_load("jobstreet_sg.json"))


def test_seek_source_one_search_per_keyword_with_where():
    client = _SeekClient()
    out = src.SOURCES["jobstreet_sg"](client, ["software engineer", "backend"], ["Singapore"],
                                      log=lambda _m: None)
    assert [c[0] for c in client.calls] == ["https://sg.jobstreet.com/api/jobsearch/v5/search"] * 2
    assert [c[1]["keywords"] for c in client.calls] == ["software engineer", "backend"]
    assert all(c[1]["siteKey"] == "SG-Main" and c[1]["where"] == "Singapore" for c in client.calls)
    assert out["refs"] == []
    urls = [m["url"] for m in out["manual"]]
    assert urls and len(urls) == len(set(urls))                             # deduped across searches
    assert all("JobStreet SG" in m["reason"] and "your own account" in m["reason"] for m in out["manual"])


def test_seek_source_caps_searches_and_has_every_market():
    client = _SeekClient()
    out = src.SOURCES["seek_au"](client, [f"k{i}" for i in range(7)], [], log=lambda _m: None)
    assert len(client.calls) == 5 and "where" not in client.calls[0][1]
    assert client.calls[0][0].startswith("https://au.seek.com/")
    assert any("first 5 keywords" in w for w in out["warnings"])
    assert set(src.SEEK_SITES) == {"seek_au", "seek_nz", "jobstreet_sg", "jobstreet_my",
                                   "jobstreet_ph", "jobstreet_id"}


def test_seek_aliases():
    assert src.resolve_sources(["Seek", "jobstreet-singapore", "jobsdb_hk"]) == (
        ["seek_au", "jobstreet_sg"], ["jobsdb_hk"])                         # JobsDB is blocked: unknown


def test_himalayas_keeps_paging_when_a_full_page_has_a_job_without_a_url():
    page = _load("himalayas_search.json")
    full = {**page, "jobs": (page["jobs"] * 4)[:19] + [{"title": "no link"}]}
    full["jobs"] = [{**j, "guid": f"https://himalayas.app/j/{i}"} if j.get("guid") else j
                    for i, j in enumerate(full["jobs"])]
    client = _Client({"himalayas.app": _Resp(full)})
    src.himalayas_source(client, ["engineer"], [], log=_no_log)
    assert [p["page"] for _u, p in client.calls] == [1, 2]


def test_arbeitnow_reads_links_in_entity_encoded_descriptions():
    data = {"data": [{"slug": "x", "url": "https://www.arbeitnow.com/jobs/x", "title": "Engineer",
                      "company_name": "Acme", "remote": True, "location": "Berlin", "job_types": [],
                      "description": "&lt;p&gt;&lt;a href=&quot;https://jobs.lever.co/acme/"
                                     "11111111-1111-1111-1111-111111111111&quot;&gt;Apply here&lt;/a&gt;&lt;/p&gt;"}]}
    out = src.arbeitnow_source(_Client({"arbeitnow.com": _Resp(data)}), [], [], log=_no_log)
    assert out["refs"] == [BoardRef("lever", "acme", "11111111-1111-1111-1111-111111111111")]


# ── job type / remote scope filters (part 2) ─────────────────────────────────

def _f(types="", scope="", unknown=True):
    from src.jobapply.tools.ats_common import ListingFilter, parse_employment_types, split_list
    return ListingFilter(parse_employment_types(types)[0], split_list(scope), unknown)


def test_leads_carry_canonical_employment_types():
    out = src.himalayas_source(_Client(), [], [], log=_no_log)
    leads = {m["title"]: m for m in out["manual"]}
    assert leads["Game Developer"]["employment_types"] == ["contract"]
    assert leads["Fractional CTO"]["employment_types"] == ["part_time"]
    assert out["filtered"] == {"type": 0, "scope": 0}


def test_type_filter_keeps_only_matching_listings_and_counts_the_rest():
    out = src.himalayas_source(_Client(), [], [], log=_no_log, filters=_f("contract, part-time"))
    assert {m["title"] for m in out["manual"]} == {"Game Developer", "Fractional CTO"}
    assert out["filtered"] == {"type": 3, "scope": 0}
    out = src.jobicy_source(_Client(), [], [], log=_no_log, filters=_f("internship"))
    assert [m["title"] for m in out["manual"]] == ["Community Intern (Reedsy Learning)"]


def test_scope_filter_reads_hire_countries_and_drops_onsite_jobs():
    out = src.himalayas_source(_Client(), [], [], log=_no_log, filters=_f(scope="asia, taiwan"))
    # Worldwide (hivex ×2) and the APAC country list naming Taiwan; not US/UK/PH-only.
    assert {m["title"] for m in out["manual"]} == {
        "Full Stack Engineer (China)", "Senior Python developer", "Python developer"}
    assert out["filtered"]["scope"] == 2
    out = src.arbeitnow_source(_Client(), [], [], log=_no_log, filters=_f(scope="europe"))
    # Arbeitnow's two remote jobs state no scope (kept); its onsite jobs are not remote.
    assert {m["title"] for m in out["manual"]} == {"Customer Incident Response Manager",
                                                   "Strategic Account Manager Public Sector (m/w/d)"}


def test_unknown_type_listings_are_kept_unless_switched_off():
    kept = src.remoteok_source(_Client(), [], [], log=_no_log, filters=_f("contract"))
    everything = src.remoteok_source(_Client(), [], [], log=_no_log)
    untyped = [m for m in everything["manual"] if not m["employment_types"]]
    assert untyped and len(kept["manual"]) >= len(untyped)
    strict = src.remoteok_source(_Client(), [], [], log=_no_log, filters=_f("contract", unknown=False))
    assert all("contract" in m["employment_types"] for m in strict["manual"])


def test_filter_runs_before_routing_an_ats_link():
    data = {"jobs": [{"title": "Backend Engineer", "companyName": "Acme", "guid": "https://himalayas.app/x",
                      "employmentType": "Full Time",
                      "description": 'To apply, <a href="https://jobs.lever.co/acme/'
                                     '11111111-1111-1111-1111-111111111111">click here</a>.'}]}
    out = src.himalayas_source(_Client({"himalayas.app": _Resp(data)}), [], [], log=_no_log,
                               filters=_f("contract"))
    assert out["refs"] == [] and out["manual"] == [] and out["filtered"]["type"] == 1


def test_remotive_wwr_and_seek_feed_their_type_and_scope():
    data = {"jobs": [{"title": "Data Engineer", "company_name": "Acme", "url": "https://remotive.com/1",
                      "job_type": "contract", "candidate_required_location": "USA, Canada"},
                     {"title": "Data Engineer", "company_name": "Beta", "url": "https://remotive.com/2",
                      "job_type": "full_time", "candidate_required_location": "Worldwide"}]}
    out = src.remotive_source(_Client({"remotive.com": _Resp(data)}), [], [], log=_no_log,
                              filters=_f("contract"))
    assert [(m["company"], m["remote_scope"]) for m in out["manual"]] == [("Acme", ["USA", "Canada"])]
    assert all(j["remote_scope"] == ["Anywhere in the World"]
               for j in src.parse_wwr_feed(_load("weworkremotely.rss")))
    seek = src.parse_seek_jobs(_load("jobstreet_sg.json"), "https://sg.jobstreet.com", "Singapore")
    assert seek and all(j["job_types"] for j in seek)
    assert src.normalize_job_types(seek[0]["job_types"]) == ["full_time"]


def test_hn_type_filter_reads_the_post_header():
    everything = src.hn_source(_Client(), [], [], log=_no_log)
    contract = src.hn_source(_Client(), [], [], log=_no_log, filters=_f("contract", unknown=False))
    total = len(everything["refs"]) + len(everything["manual"])
    assert len(contract["refs"]) + len(contract["manual"]) < total
    assert contract["filtered"]["type"] > 0
    assert all("contract" in m["employment_types"] for m in contract["manual"])


def test_collect_passes_filters_and_sums_counts_and_keeps_legacy_sources_working(mocker):
    legacy = lambda client, kw, loc, log: {"refs": [], "manual": [], "warnings": []}  # noqa: E731
    mocker.patch.dict(src.SOURCES, {"legacy": legacy})
    out = src.collect(_Client(), ["himalayas", "jobicy", "legacy"], [], [], log=_no_log,
                      filters=_f("contract"))
    # Himalayas: part-time + 3 full-time; Jobicy: part-time, internship + 2 full-time.
    assert out["filtered_by_type"] == 4 + 4 and out["filtered_by_scope"] == 0
    assert {m["source"] for m in out["manual"]} == {"himalayas", "jobicy"}


def test_run_ats_apply_reports_filter_counts_and_bad_input(tmp_path, mocker):
    mocker.patch.object(src, "SOURCES", {"himalayas": src.himalayas_source})
    out = ats.run_ats_apply(first_name="A", last_name="B", email="a@b.c", sources="himalayas",
                            employment_types="contract, gig, xyz", remote_scope="asia",
                            ledger_path=str(tmp_path / "l.json"), client=_Client(), adapters={})
    assert out["employment_types"] == ["contract", "freelance"] and out["remote_scope"] == ["asia"]
    # Type first (part-time + 3 full-time dropped), then scope on what is left:
    # the contract job hires in AU / CA / IE / NZ / UK / US, not Asia.
    assert out["filtered_by_type"] == 4 and out["filtered_by_scope"] == 1
    assert any("job type 'xyz' not recognised" in w for w in out["warnings"])
    boards_only = ats.run_ats_apply(first_name="A", last_name="B", email="a@b.c", boards="lever:acme",
                                    employment_types="contract", ledger_path=str(tmp_path / "l.json"),
                                    client=_Client(), adapters={})
    assert any("discovery-source listings only" in w for w in boards_only["warnings"])


def test_type_filter_is_sent_to_himalayas_and_jobicy():
    client = _Client()
    src.himalayas_source(client, ["engineer"], [], log=_no_log, filters=_f("contract, part-time, contract"))
    assert client.calls[0][1] == {"q": "engineer", "page": 1, "employment_type": "Contractor,Part Time"}
    client = _Client()
    src.jobicy_source(client, ["engineer"], [], log=_no_log, filters=_f("contract, part-time"))
    assert [p for _u, p in client.calls] == [{"count": 50, "tag": "engineer", "type": "contract"},
                                             {"count": 50, "tag": "engineer", "type": "part-time"}]
    # freelance / temporary have no Jobicy filter (HTTP 400): one extra unfiltered
    # request covers them (filtered locally); contract is still asked for by name.
    for other in ("freelance", "temporary"):
        client = _Client()
        src.jobicy_source(client, [], [], log=_no_log, filters=_f(f"contract, {other}"))
        assert [p for _u, p in client.calls] == [{"count": 50, "type": "contract"}, {"count": 50}]
    # keyword × type pairs share the 5-request budget.
    client = _Client()
    out = src.jobicy_source(client, ["a", "b", "c"], [], log=_no_log, filters=_f("contract, part-time"))
    assert len(client.calls) == 5 and "5 keyword / job-type pairs" in out["warnings"][0]


def test_seek_and_arbeitnow_listings_are_filtered_by_their_own_type_labels():
    client = _Client({"jobstreet.com": _Resp(_load("jobstreet_sg.json"))})
    everything = src.SOURCES["jobstreet_sg"](client, [], [], log=_no_log)
    part_time = src.SOURCES["jobstreet_sg"](client, [], [], log=_no_log, filters=_f("part-time", unknown=False))
    assert everything["manual"] and all(m["employment_types"] for m in everything["manual"])
    assert all("part_time" in m["employment_types"] for m in part_time["manual"])
    assert part_time["filtered"]["type"] == len(everything["manual"]) - len(part_time["manual"])
    out = src.arbeitnow_source(_Client(), [], [], log=_no_log, filters=_f("part_time, freelance", unknown=False))
    assert {m["title"][:20] for m in out["manual"]} == {"Werkstudent Influenc", "Senior ICT-System-Sp"}


def test_blank_scope_entries_are_ignored_and_unknown_type_switch_reaches_the_run(tmp_path, mocker):
    from src.jobapply.tools.ats_common import ListingFilter
    assert ListingFilter([], ["", "  "]).active is False
    mocker.patch.object(src, "SOURCES", {"remoteok": src.remoteok_source})
    kw = dict(first_name="A", last_name="B", email="a@b.c", sources="remoteok", employment_types="contract",
              ledger_path=str(tmp_path / "l.json"), client=_Client(), adapters={})
    kept = ats.run_ats_apply(**kw)
    strict = ats.run_ats_apply(**kw, include_unknown_type=False)
    assert len(strict["manual"]) < len(kept["manual"])
    assert strict["filtered_by_type"] > kept["filtered_by_type"]


def test_a_type_himalayas_cannot_name_is_filtered_locally_not_server_side():
    # Himalayas has no "freelance" label: asking for Contractor would hide the
    # rest, so the request goes unfiltered and the listing filter decides.
    client = _Client()
    out = src.himalayas_source(client, [], [], log=_no_log, filters=_f("freelance, contract"))
    assert "employment_type" not in client.calls[0][1]
    assert out["manual"] and all("contract" in m["employment_types"] for m in out["manual"])


@pytest.mark.parametrize("text", ["Remote", "remote", "Fully remote", "100% Remote", "Remote only"])
def test_a_bare_remote_location_is_no_hire_scope(text):
    assert src._scope_list(text) == []
    assert src._scope_list(f"{text}, Canada") == ["Canada"]
    from src.jobapply.tools.ats_common import ListingFilter
    assert ListingFilter([], ["asia"]).reject([], src._scope_list(text), False) == ""


@pytest.mark.parametrize("header, onsite", [
    ("Acme | Engineer | NYC | Onsite | Full-time", True),
    ("Acme | Engineer | Berlin (hybrid)", True),
    ("Acme | Engineer | Onsite or Remote (US)", False),
    ("Acme | Engineer | REMOTE", False),
    ("Acme | Engineer | Taipei", False),            # not stated: kept
])
def test_hn_posts_that_say_onsite_fail_a_remote_scope_filter(header, onsite):
    assert src._onsite_text(header) is onsite
    from src.jobapply.tools.ats_common import ListingFilter
    assert (ListingFilter([], ["taiwan"]).reject([], [], src._onsite_text(header)) == "scope") is onsite


def test_seek_jobs_are_onsite_unless_they_say_remote():
    data = {"data": [{"id": 1, "title": "Engineer", "locations": [{"label": "Sydney NSW"}]},
                     {"id": 2, "title": "Engineer (Remote)", "locations": [{"label": "Sydney NSW"}]},
                     {"id": 3, "title": "Engineer", "teaser": "Work from home role",
                      "locations": [{"label": "Melbourne VIC"}]}]}
    jobs = src.parse_seek_jobs(data, "https://www.seek.com.au", "Australia")
    assert [j["onsite"] for j in jobs] == [True, False, False]


# ── Working Nomads (part 4) ──────────────────────────────────────────────────

def test_working_nomads_reads_redirects_to_the_employer_page():
    client = _Client()
    out = src.workingnomads_source(client, [], [], log=_no_log)
    leads = {m["url"]: m for m in out["manual"]}
    assert "https://career.proxify.io/apply?utm_source=workingnomads" in leads
    proxify = leads["https://career.proxify.io/apply?utm_source=workingnomads"]
    assert proxify["source_url"] == "https://www.workingnomads.com/job/go/2086726/"
    assert "employer's page" in proxify["reason"]
    # A redirect that stays on Working Nomads (confirm-location) keeps the board link.
    telus = [m for m in out["manual"] if m["company"] == "TELUS Digital"]
    assert telus and all(m["url"] == m["source_url"] for m in telus)
    assert "doesn't expose" in telus[0]["reason"]
    assert len(out["manual"]) == 6 and out["refs"] == []
    assert out["manual"][0]["remote_scope"][0] == "Europe"


def test_working_nomads_routes_an_ats_redirect_and_reads_only_matching_listings(mocker):
    mocker.patch.dict(WN_REDIRECTS, {"2087124": "https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111"})
    client = _Client()
    out = src.workingnomads_source(client, ["devops"], [], log=_no_log)
    assert out["refs"] == [BoardRef("lever", "acme", "11111111-1111-1111-1111-111111111111")]
    redirects = [u for u, _p in client.calls if "/job/go/" in u]
    assert redirects == ["https://www.workingnomads.com/job/go/2087124/"]   # only the match


def test_working_nomads_redirect_budget_and_scope_text(monkeypatch):
    monkeypatch.setattr(src, "_WN_MAX_REDIRECTS", 2)
    client = _Client()
    src.workingnomads_source(client, [], [], log=_no_log)
    assert len([u for u, _p in client.calls if "/job/go/" in u]) == 2
    jobs = {j["company"]: j for j in src.parse_working_nomads_jobs(_load("workingnomads.json"))}
    # "Time zone: CET (+/- 3 hours)" is one scope entry, not split at the slash.
    assert jobs["Proxify"]["remote_scope"] == ["Time zone: CET (+/- 3 hours)"]
    assert src.resolve_sources(["Working Nomads"]) == (["workingnomads"], [])


def test_collect_keeps_distinct_roles_behind_one_employer_page(mocker):
    # Three lemon.io roles on Working Nomads all redirect to the same page.
    def wn(client, keywords, locations, log=_no_log):
        return {"refs": [], "warnings": [], "manual": [
            {"source": "workingnomads", "title": t, "url": "https://lemon.io/for-developers/",
             "source_url": f"https://www.workingnomads.com/job/go/{i}/"}
            for i, t in enumerate(["Senior Vue Developer", "Senior C++ Developer", "Senior Vue  developer"])]}

    def other(client, keywords, locations, log=_no_log):   # the same role, seen on a second board
        return {"refs": [], "warnings": [], "manual": [
            {"source": "remotive", "title": "Senior C++ Developer", "url": "https://lemon.io/for-developers/"}]}
    mocker.patch.dict(src.SOURCES, {"workingnomads": wn, "remotive": other})
    out = src.collect(_Client(), ["workingnomads", "remotive"], [], [])
    assert [m["title"] for m in out["manual"]] == ["Senior Vue Developer", "Senior C++ Developer"]


def test_working_nomads_redirect_to_a_whole_ats_board_is_a_link_not_a_board_ref(mocker):
    mocker.patch.dict(WN_REDIRECTS, {"2087124": "https://jobs.lever.co/acme"})
    out = src.workingnomads_source(_Client(), ["devops"], [], log=_no_log)
    assert out["refs"] == []                       # not every Acme job, just this one lead
    lead = next(m for m in out["manual"] if m["title"] == "Senior DevOps Engineer")
    assert lead["url"] == "https://jobs.lever.co/acme"
    assert lead["source_url"] == "https://www.workingnomads.com/job/go/2087124/"
