"""LinkedIn external jobs → where they are really applied to. No network."""
import pytest

from src.jobapply.core.board import BoardMissing
from src.jobapply.tools import apply_target as at
from src.jobapply.tools import ats_resolver as res
from src.jobapply.tools.ats_paste import page_job
from src.jobapply.tools.ats_router import BoardRef, detect_ats

UUID = "0b5e7c1a-1234-4abc-8def-0123456789ab"
WD = "https://acme.wd3.myworkdayjobs.com/en-US/Careers"


@pytest.mark.parametrize("tail,job", [
    ("/job/Taipei/Engineer_R123", "Engineer_R123"),
    ("/job/Taipei/Engineer_R123/apply", "Engineer_R123"),
    ("/job/Taipei/Engineer_R123/apply/autofillWithResume?source=LinkedIn", "Engineer_R123"),
    ("/job/Engineer_R123", "Engineer_R123"),
    ("", ""),
])
def test_workday_apply_links_name_the_job(tail, job):
    assert detect_ats(WD + tail) == BoardRef("workday", "acme.wd3/Careers", job)


def test_workday_apply_link_without_a_job_is_not_widened_to_the_board():
    assert detect_ats(WD + "/job/apply") is None


def test_page_with_related_jobs_uses_the_requisition_in_its_address():
    page = "".join(f'<a href="{WD}/job/X/{s}/apply">Apply now</a>' for s in ("Eng_R00353094", "Ops_R00383797"))
    assert page_job("https://acme.com/job-details/R00353094", page).job_id == "Eng_R00353094"
    assert page_job("https://acme.com/job-details/R0035309", page) is None      # only a prefix
    assert page_job("https://acme.com/careers", page) is None


def _job(i, title, loc=""):
    return {"job_id": str(i), "title": title, "location": loc}


def test_pick_job_checks_title_and_place():
    jobs = [_job(1, "AI Engineer", "Berlin, Germany"), _job(2, "AI Engineer", "Taipei, Taiwan"),
            _job(3, "Data Engineer", "Berlin, Germany")]
    assert res.pick_job(jobs, "AI  engineer", "Taipei City, Taiwan")["job_id"] == "2"
    assert res.pick_job(jobs, "Data Engineer", "Taipei, Taiwan") is None         # another country
    assert res.pick_job(jobs, "AI Engineer") is None                             # can't tell which
    assert res.pick_job([_job(1, "AI Engineer", "Tokyo, Japan"), _job(2, "AI Engineer", "Osaka, Japan")],
                        "AI Engineer", "Osaka, Osaka, Japan")["job_id"] == "2"


def test_non_latin_titles_are_compared():
    assert res.pick_job([_job(1, "業務經理")], "後端工程師") is None
    assert res.pick_job([_job(1, "AI 工程師")], "AI エンジニア") is None
    assert res.pick_job([_job(1, "後端工程師")], "後端工程師")["job_id"] == "1"
    assert res.pick_job([_job(1, "!!")], "??") is None


@pytest.mark.parametrize("ref,entry", [
    (BoardRef("greenhouse", "acme", "12"), "greenhouse:acme/12"),
    (BoardRef("lever", "acme", UUID, "eu"), f"https://jobs.eu.lever.co/acme/{UUID}"),
    (BoardRef("greenhouse", "acme"), ""),
])
def test_board_entry_reads_back_as_the_same_job(ref, entry):
    assert at.board_entry(ref) == entry


def _row(n, url, title="AI Engineer", company="Acme", location="Taipei, Taiwan"):
    return {"job_id": str(n), "title": title, "company": company, "location": location,
            "apply_url": url, "ats": "", "ats_supported": False}


@pytest.fixture
def lookups(monkeypatch, tmp_path):
    """Employer pages and boards as fakes; records the pages read."""
    read = []
    pages = {"https://acme.com/1": BoardRef("greenhouse", "acme", "11")}

    def resolve(client, url, log):
        read.append(url)
        return (pages[url], None) if url in pages else (None, {"reason": "no ATS job on the page"})

    def discover(adapter, client, ref, search=()):
        boards = {("ashby", "beta"): [_job(UUID, "AI Engineer", "Taipei")],
                  ("lever", "gamma"): [_job(UUID, "AI Engineer", "Taiwan")]}
        if (ref.platform, ref.company) not in boards:
            raise BoardMissing("no such board")
        return boards[(ref.platform, ref.company)]

    monkeypatch.setattr(at, "resolve_pasted_link", resolve)
    monkeypatch.setattr(res, "PROBE_GAP_S", 0)
    monkeypatch.setenv("ATS_RESOLVER_ENABLED", "1")          # off in conftest
    monkeypatch.setenv("ATS_RESOLVER_CACHE", str(tmp_path / "cache.json"))
    monkeypatch.setattr(res, "load_board_caches", lambda _paths: {})
    return read, discover


def _run(rows, discover, **kw):
    adapters = {p: object() for p in res.RESOLVER_PLATFORMS}
    return at.resolve_external({"external": rows, "summary": "Scanned.", "warnings": ["w"], **kw},
                               client=object(), adapters=adapters, discover=discover)


def test_every_row_gets_a_verdict_and_the_boards_follow(lookups):
    read, discover = lookups
    direct = f"https://jobs.lever.co/acme/{UUID}?a=1,2"
    rows = [_row(1, direct), _row(2, "https://acme.com/1"), _row(3, "https://beta.com/x", company="Beta"),
            _row(4, "https://jobs.lever.co/gamma"), _row(5, WD + "/job/Taipei/Eng_R1/apply"),
            _row(6, "https://acme.jobs.personio.de/job/9"), _row(7, "https://nowhere.example/1", company="Nowhere")]
    out = _run(rows, discover)
    assert [(r["status"], r["via"]) for r in rows] == [
        ("auto", "apply link"), ("auto", "employer page"), ("auto", "company + title"),
        ("auto", "board + title"), ("needs_account", "apply link"), ("manual", "apply link"), ("manual", "")]
    assert out["ats_boards"].split(",") == [direct.replace(",", "%2C"), "greenhouse:acme/11",
                                            f"ashby:beta/{UUID}", f"lever:gamma/{UUID}"]
    assert out["needs_account_boards"] == WD + "/job/Taipei/Eng_R1/apply"
    assert out["external_by_status"] == {"auto": 4, "needs_account": 1, "manual": 2}
    assert all(r["reason"] for r in rows if r["status"] != "auto")
    assert all(r["ats_supported"] == (r["status"] == "auto") for r in rows)
    assert not any("lever.co" in u or "workday" in u for u in read)            # pages only for unknown links
    assert out["summary"].startswith("Scanned. External jobs: 4 ready")


def test_a_lookup_crash_keeps_the_scan(lookups, monkeypatch):
    _, discover = lookups
    monkeypatch.setattr(at, "resolve_employers", lambda *a, **k: 1 / 0)
    rows = [_row(1, f"https://jobs.lever.co/acme/{UUID}"), _row(2, "https://nowhere.example/1")]
    out = _run(rows, discover)
    assert [r["status"] for r in rows] == ["auto", "manual"]
    assert out["warnings"][0] == "w" and "stay manual" in out["warnings"][1]


def test_pages_over_the_run_limit_say_so(lookups, monkeypatch):
    read, discover = lookups
    monkeypatch.setattr(at, "MAX_PASTED_FETCHES", 1)
    monkeypatch.setenv("ATS_RESOLVER_ENABLED", "0")
    rows = [_row(1, "https://a.example/1"), _row(2, "https://b.example/1")]
    _run(rows, discover)
    assert read == ["https://a.example/1"] and "not checked" in rows[1]["reason"]
