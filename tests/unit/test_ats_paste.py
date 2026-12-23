"""Links pasted into ats_apply's boards: splitting, job boards never requested,
employer pages resolved to one ATS job or left manual. No network."""
import httpx
import pytest

from src.automation.tools import ats_apply_tool, ats_paste
from src.automation.tools.ats_paste import (
    job_board_reason,
    page_job,
    resolve_pasted_link,
    split_boards,
)
from src.automation.tools.ats_router import BoardRef
from src.automation.tools.tw_association_tool import _reject_reason as real_reject

UUID = "11111111-1111-1111-1111-111111111111"
LEVER = f"https://jobs.lever.co/acme/{UUID}"


@pytest.fixture
def web(monkeypatch):
    """A client over fake pages; ``web.seen`` lists every URL requested."""
    monkeypatch.setattr(ats_paste, "_reject_reason", lambda url: "")
    pages: dict[str, httpx.Response] = {}
    seen: list[str] = []

    def handler(req):
        seen.append(str(req.url))
        return pages.get(str(req.url), httpx.Response(404))
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    client.pages, client.seen = pages, seen
    return client


def _page(body):
    return httpx.Response(200, html=body)


def _resolve(client, url):
    return resolve_pasted_link(client, url, lambda _m: None)


@pytest.mark.parametrize("text,expected", [
    ("lever:acme, ashby:x", ["lever:acme", "ashby:x"]),
    (f"{LEVER}\r\nhttps://a.example/1\n\n{LEVER}", [LEVER, "https://a.example/1"]),
    (f"Backend Engineer - Acme <{LEVER}>", [LEVER]),
    (f"I like this one: {LEVER}.", [LEVER]),
    (f"(see {LEVER}).", [LEVER]),
    (f"{LEVER}!", [LEVER]),
    ("https://a.example/1 https://b.example/2", ["https://a.example/1", "https://b.example/2"]),
    ("jobs.lever.co/acme", ["jobs.lever.co/acme"]),
    ("not a board", ["not a board"]),
    ("", []),
])
def test_split_boards(text, expected):
    assert split_boards(text) == expected


def test_job_board_hosts():
    assert "Indeed" in job_board_reason("https://tw.indeed.com/viewjob?jk=1")
    assert job_board_reason("https://INDEED.com/x")
    assert not job_board_reason("https://notindeed.com/x")
    assert not job_board_reason("https://acme.example/?ref=indeed.com")


@pytest.mark.parametrize("url", ["https://tw.indeed.com/viewjob?jk=abc", "https://www.linkedin.com/jobs/view/1"])
def test_job_board_links_are_never_requested(web, url):
    ref, lead = _resolve(web, url)
    assert ref is None and lead["url"] == url and "paste" in lead["reason"]
    assert web.seen == []


def test_redirect_to_job_board_is_not_followed(web):
    web.pages["https://s.example/a"] = httpx.Response(302, headers={"location": "https://tw.indeed.com/viewjob?jk=1"})
    ref, lead = _resolve(web, "https://s.example/a")
    assert ref is None and "Indeed" in lead["reason"] and web.seen == ["https://s.example/a"]


def test_redirect_to_ats_job(web):
    web.pages["https://s.example/a"] = httpx.Response(302, headers={"location": LEVER})
    assert _resolve(web, "https://s.example/a") == (BoardRef("lever", "acme", UUID), None)
    web.pages["https://s.example/b"] = httpx.Response(302, headers={"location": "https://jobs.lever.co/acme"})
    ref, lead = _resolve(web, "https://s.example/b")
    assert ref is None and lead                                   # a whole board is not one job


@pytest.mark.parametrize("url,page,expected", [
    ("https://a.example/jobs?gh_jid=42",
     '<script src="https://boards.greenhouse.io/embed/job_board/js?for=Acme"></script>', BoardRef("greenhouse", "acme", "42")),
    ("https://a.example/jobs?gh_jid=42",
     '<iframe src="https://job-boards.greenhouse.io/embed/job_app?token=42&amp;for=acme">', BoardRef("greenhouse", "acme", "42")),
    ("https://a.example/jobs?gh_jid=42", "greenhouse.io/embed/job_board?for=a greenhouse.io/embed/job_board?for=b", None),
    ("https://a.example/jobs?gh_jid=42", f'<a href="{LEVER}">Apply</a>', None),
    (f"https://a.example/jobs?ashby_jid={UUID}",
     '<script src="https://jobs.ashbyhq.com/Acme/embed?version=2"></script>', BoardRef("ashby", "Acme", UUID)),
    ("https://a.example/be", f'<a href="{LEVER}">Apply now</a>', BoardRef("lever", "acme", UUID)),
    ("https://a.example/be", f'<a href="{LEVER}">See our other role</a>', None),
    ("https://a.example/be", '<a href="https://jobs.lever.co/acme">Apply</a>', None),
    ("https://a.example/be", f'<a href="{LEVER}">Apply</a><a href="{LEVER[:-1]}2">Apply</a>', None),
])
def test_page_job(url, page, expected):
    assert page_job(url, page) == expected


def test_job_id_survives_a_redirect_that_drops_it(web):
    web.pages["https://a.example/job/?gh_jid=42"] = httpx.Response(302, headers={"location": "/jobs/42"})
    web.pages["https://a.example/jobs/42"] = _page(
        "<script src='https://boards.greenhouse.io/embed/job_board/js?for=acme'></script>")
    assert _resolve(web, "https://a.example/job/?gh_jid=42")[0] == BoardRef("greenhouse", "acme", "42")


@pytest.mark.parametrize("published_on,found", [
    ("https://www.acme.com/listing/42", True),
    ("https://acme.io/listing/42", False),                       # another company's "acme" board
    ("https://job-boards.greenhouse.io/acme/jobs/42", False),    # doesn't say whose site it is
])
def test_board_guessed_from_domain_needs_matching_site(web, published_on, found):
    web.pages["https://careers.acme.com/x?gh_jid=42"] = _page("<p>no embed</p>")
    web.pages["https://boards-api.greenhouse.io/v1/boards/acme/jobs/42"] = httpx.Response(
        200, json={"absolute_url": published_on})
    ref, lead = _resolve(web, "https://careers.acme.com/x?gh_jid=42")
    assert (ref == BoardRef("greenhouse", "acme", "42")) is found and (lead is None) is found


def test_unreadable_page_is_manual(web):
    ref, lead = _resolve(web, "https://a.example/gone")
    assert ref is None and "HTTP 404" in lead["reason"]


def test_private_address_refused_on_first_hop_and_redirect(web, monkeypatch):
    monkeypatch.setattr(ats_paste, "_reject_reason",
                        lambda url: real_reject(url) if "127.0.0.1" in url else "")
    web.pages["https://s.example/a"] = httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
    for url in ("http://127.0.0.1/admin", "https://s.example/a"):
        ref, lead = _resolve(web, url)
        assert ref is None and "non-public" in lead["reason"]
    assert web.seen == ["https://s.example/a"]


def test_runner_manual_only_needs_no_resume(web):
    out = ats_apply_tool.run_ats_apply(boards="https://tw.indeed.com/viewjob?jk=1", first_name="A", last_name="B",
                                       email="a@b.c", resume_path="/nope.pdf", client=web, adapters={"x": _Fake()})
    assert "error" not in out and out["applied"] == [] and out["jobs_found"] == 0
    assert out["manual_count"] == 1 and out["manual"][0]["source"] == "pasted link"
    assert web.seen == []


class _Fake(ats_apply_tool.Adapter):
    platform, label = "lever", "Lever"

    def __init__(self):
        self.applied = []

    def discover(self, client, ref):
        return [{"platform": "lever", "token": ref.company, "job_id": i, "title": "Designer", "company": "Acme",
                 "location": "Paris", "url": "u", "apply_url": "a"} for i in (UUID, "other")]

    def load_form(self, client, job):
        return {}

    def plan(self, form, job, profile, answer_fn):
        return [], []

    def apply(self, page, job, answers, dry_run, log):
        assert dry_run
        self.applied.append(job["job_id"])
        return {**ats_apply_tool.entry_for(job, answers), "status": "prepared", "submitted": False}


def test_runner_applies_to_only_the_pasted_job(web, tmp_path, mocker):
    mocker.patch.object(ats_apply_tool, "launch_browser")
    mocker.patch("playwright.sync_api.sync_playwright")
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF")
    web.pages["https://a.example/be"] = _page(f'<a href="{LEVER}">Apply now</a>')
    fake = _Fake()
    out = ats_apply_tool.run_ats_apply(
        boards="https://a.example/be\nhttps://tw.indeed.com/viewjob?jk=1", keywords="backend", first_name="A",
        last_name="B", email="a@b.c", resume_path=str(cv), client=web, adapters={"lever": fake},
        ledger_path=str(tmp_path / "l.json"))
    assert fake.applied == [UUID]                 # keyword filter skipped; the board's other job untouched
    assert [m["source"] for m in out["manual"]] == ["pasted link"]
