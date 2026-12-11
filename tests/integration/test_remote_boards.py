"""Remote job boards in ats_apply, end to end (doc/remote-boards-apply-design.md).

A run goes through the real executor → ATSApplyFlow → run_ats_apply →
discovery sources (and, in later parts, the filters and the employer
resolver). Only the network is fake: an ``httpx.MockTransport`` serves the
trimmed real responses in tests/fixtures/ats/. No browser is opened.
"""
import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session

from src.automation import cancellation
from src.models import Job, Run

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
_REAL_CLIENT = httpx.Client


def _fixture(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class Net:
    """Routes a request URL to a canned response; records every request."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.routes: list[tuple[str, object]] = [
            ("himalayas.app/jobs/api", lambda r: httpx.Response(200, json=_fixture("himalayas_search.json"))),
            ("jobicy.com/api/jobs", lambda r: httpx.Response(200, json=_fixture("jobicy_jobs.json"))),
            ("arbeitnow.com/api/job-board-api", lambda r: httpx.Response(200, json=_fixture("arbeitnow_page1.json"))),
        ]

    def add(self, fragment, handler):
        self.routes.insert(0, (fragment, handler))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for fragment, handler in self.routes:
            if fragment in str(request.url):
                return handler(request)
        return httpx.Response(404, json={"error": "not found"})

    def hits(self, fragment):
        return [r for r in self.requests if fragment in str(r.url)]


@pytest.fixture
def net(mocker):
    """Every httpx.Client the run creates talks to ``Net`` instead of the internet."""
    n = Net()

    def client(*args, **kwargs):
        kwargs.pop("transport", None)
        return _REAL_CLIENT(*args, transport=httpx.MockTransport(n), **kwargs)

    mocker.patch("httpx.Client", side_effect=client)
    return n


@pytest.fixture
def run_job(test_engine, mocker, tmp_path, monkeypatch):
    """Create an ats_apply job + run in the test DB and execute it for real."""
    mocker.patch("src.automation.executor.get_engine", return_value=test_engine)
    mocker.patch("src.database.get_engine", return_value=test_engine)    # run log lines
    monkeypatch.setenv("ATS_LEDGER", str(tmp_path / "ledger.json"))

    async def _run(payload: dict) -> tuple[Run, dict]:
        from src.automation.executor import execute_run
        payload = {"first_name": "Test", "last_name": "User", "email": "t@example.com",
                   "dry_run": True, "max_retries": 0, **payload}
        with Session(test_engine) as s:
            job = Job(name="remote boards", job_type="ats_apply", payload=json.dumps(payload))
            s.add(job)
            s.commit()
            s.refresh(job)
            run = Run(job_id=job.id, status="pending")
            s.add(run)
            s.commit()
            s.refresh(run)
            run_id = run.id
        # registry.register does this for a real launch: SQLite reuses run ids,
        # and an earlier test may have cancelled one with this id.
        cancellation.clear(run_id)
        await execute_run(run_id, "ats_apply", payload)
        with Session(test_engine) as s:
            run = s.get(Run, run_id)
            return run, json.loads(run.result or "{}")
    return _run


# ── part 1: the new discovery sources ────────────────────────────────────────

async def test_run_collects_leads_from_the_new_boards(net, run_job):
    run, result = await run_job({"sources": "himalayas, jobicy, arbeitnow"})
    assert run.status == "success", run.error
    by_source = {}
    for m in result["manual"]:
        by_source.setdefault(m["source"], []).append(m)
    assert set(by_source) == {"himalayas", "jobicy", "arbeitnow"}
    # Each lead links back to the board it came from, with what the board said.
    game = next(m for m in by_source["himalayas"] if m["title"] == "Game Developer")
    assert game["source_url"].startswith("https://himalayas.app/") and game["job_types"] == ["Contractor"]
    assert all(m["url"].startswith("https://jobicy.com/jobs/") for m in by_source["jobicy"])
    # Arbeitnow's onsite jobs are not presented as remote.
    assert next(m for m in by_source["arbeitnow"] if m["company"] == "Elastic")["location"] == "Germany"
    assert result["applied"] == [] and net.hits("himalayas.app") and net.hits("arbeitnow.com")
    # The flow really ran: its own log lines are on the run.
    logs = "\n".join(e["msg"] for e in json.loads(run.log or "[]"))
    assert "himalayas: " in logs and "ATS apply run complete" in logs


async def test_a_board_that_is_down_does_not_fail_the_run(net, run_job):
    net.add("jobicy.com", lambda r: httpx.Response(503))
    run, result = await run_job({"sources": "himalayas, jobicy"})
    assert run.status == "success", run.error
    assert any(w.startswith("jobicy: source unavailable") for w in result["warnings"])
    assert {m["source"] for m in result["manual"]} == {"himalayas"}


async def test_token_clients_can_create_a_dry_run_with_the_new_sources(anon_client, test_engine, mocker):
    from unittest.mock import AsyncMock

    from src import api_tokens, rate_limit
    from src.auth import hash_password
    from src.models import User
    mocker.patch("src.automation.launcher._run_in_background", new=AsyncMock())
    rate_limit.reset()
    with Session(test_engine) as s:
        u = User(username="bob", password_hash=hash_password("password123"), is_active=True,
                 allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        _, token = api_tokens.create(s, u, "t", "read,run")
    h = {"Authorization": f"Bearer {token}"}
    payload = {"sources": "himalayas, jobicy, arbeitnow", "first_name": "A", "last_name": "B",
               "email": "a@example.com", "dry_run": True, "create_workday_accounts": False}
    resp = await anon_client.post("/api/jobs", headers=h, json={"name": "rb", "job_type": "ats_apply",
                                                               "payload": payload})
    assert resp.status_code == 201, resp.text
    resp = await anon_client.post(f"/api/jobs/{resp.json()['id']}/run", headers=h)
    assert resp.status_code == 202, resp.text
    rate_limit.reset()


async def test_manifest_lists_the_new_sources_in_the_form(client):
    resp = await client.get("/api/automations/manifest")
    assert resp.status_code == 200
    spec = next(a for a in resp.json()["automations"] if a["job_type"] == "ats_apply")
    sources = next(f for f in spec["fields"] if f["name"] == "sources")
    for name in ("himalayas", "jobicy", "arbeitnow"):
        assert name in sources["help"]


# ── part 2: employment-type and remote-scope filters ─────────────────────────

async def test_type_filter_limits_the_leads_and_reaches_the_boards(net, run_job):
    run, result = await run_job({"sources": "himalayas, jobicy, arbeitnow", "keywords": "developer",
                                 "employment_types": "contract, part_time", "include_unknown_type": False})
    assert run.status == "success", run.error
    assert result["employment_types"] == ["contract", "part_time"]
    assert result["filtered_by_type"] > 0
    assert result["manual"] and all({"contract", "part_time"} & set(m["employment_types"])
                                    for m in result["manual"])
    # The boards that can filter server-side were asked to.
    assert all("employment_type" in r.url.params for r in net.hits("himalayas.app"))
    assert {r.url.params.get("type") for r in net.hits("jobicy.com")} >= {"contract", "part-time"}


async def test_scope_filter_drops_listings_outside_the_wanted_region(net, run_job):
    everything = (await run_job({"sources": "himalayas, arbeitnow"}))[1]
    run, result = await run_job({"sources": "himalayas, arbeitnow", "remote_scope": "worldwide"})
    assert run.status == "success", run.error
    assert result["filtered_by_scope"] > 0
    assert len(result["manual"]) == len(everything["manual"]) - result["filtered_by_scope"]
    # Arbeitnow's onsite German jobs are never "remote anywhere".
    assert not any(m["source"] == "arbeitnow" and m["location"] == "Germany" for m in result["manual"])


async def test_token_payload_accepts_the_filters_and_rejects_typos(anon_client, test_engine, mocker):
    from unittest.mock import AsyncMock

    from src import api_tokens, rate_limit
    from src.auth import hash_password
    from src.models import User
    mocker.patch("src.automation.launcher._run_in_background", new=AsyncMock())
    rate_limit.reset()
    with Session(test_engine) as s:
        u = User(username="eve", password_hash=hash_password("password123"), is_active=True,
                 allowed_automations="*")
        s.add(u)
        s.commit()
        s.refresh(u)
        _, token = api_tokens.create(s, u, "t", "read,run")
    h = {"Authorization": f"Bearer {token}"}
    payload = {"sources": "himalayas", "first_name": "A", "last_name": "B", "email": "a@example.com",
               "dry_run": True, "create_workday_accounts": False, "employment_types": "contract",
               "remote_scope": "worldwide, europe", "include_unknown_type": False}
    ok = await anon_client.post("/api/jobs", headers=h, json={"name": "f", "job_type": "ats_apply",
                                                             "payload": payload})
    assert ok.status_code == 201, ok.text
    bad = await anon_client.post("/api/jobs", headers=h, json={
        "name": "f", "job_type": "ats_apply", "payload": {**payload, "employment_type": "contract"}})
    assert bad.status_code == 422, bad.text
    rate_limit.reset()


async def test_manifest_shows_the_filter_fields_with_their_defaults(client):
    resp = await client.get("/api/automations/manifest")
    spec = next(a for a in resp.json()["automations"] if a["job_type"] == "ats_apply")
    fields = {f["name"]: f for f in spec["fields"]}
    assert fields["include_unknown_type"]["default"] is True
    assert not fields["employment_types"].get("default") and not fields["remote_scope"].get("default")


# ── part 3: the employer resolver ────────────────────────────────────────────

@pytest.fixture
def resolver_on(monkeypatch, mocker, tmp_path):
    """Resolver on, with a temp cache, no scan caches, no browser."""
    from src.automation.tools import ats_apply_tool as ats
    from src.automation.tools import ats_resolver as res
    from src.automation.tools.ats_greenhouse import GreenhouseAdapter
    monkeypatch.setenv("ATS_RESOLVER_ENABLED", "1")
    monkeypatch.setenv("ATS_RESOLVER_CACHE", str(tmp_path / "resolver.json"))
    monkeypatch.setattr(res, "BOARD_CACHE_PATHS", ())
    monkeypatch.setattr(res, "PROBE_GAP_S", 0)
    mocker.patch.object(ats, "launch_browser")
    mocker.patch("playwright.sync_api.sync_playwright")
    applied = []

    def apply(self, page, job, answers, dry_run, log):
        applied.append((job["token"], job["job_id"], dry_run))
        return {**ats.entry_for(job, answers), "status": "prepared", "submitted": False}
    mocker.patch.object(GreenhouseAdapter, "load_form", lambda self, client, job: {})
    mocker.patch.object(GreenhouseAdapter, "plan", lambda self, form, job, profile, fn: ([], []))
    mocker.patch.object(GreenhouseAdapter, "apply", apply)
    resume = tmp_path / "cv.pdf"
    resume.write_bytes(b"%PDF-1.4")
    return {"applied": applied, "cache": tmp_path / "resolver.json", "resume": str(resume)}


async def test_a_board_lead_is_resolved_to_the_employers_greenhouse_job(net, run_job, resolver_on):
    # DataAnnotation's "Game Developer" (on Himalayas) is also on its own Greenhouse board.
    net.add("boards-api.greenhouse.io/v1/boards/dataannotation/jobs", lambda r: httpx.Response(200, json={
        "jobs": [{"id": 123, "title": "Game Developer", "location": {"name": "Remote"}},
                 {"id": 124, "title": "Data Engineer", "location": {"name": "Remote"}}]}))
    run, result = await run_job({"sources": "himalayas", "employment_types": "contract",
                                 "resume_path": resolver_on["resume"]})
    assert run.status == "success", run.error
    assert result["resolved_count"] == 1
    assert result["resolved"][0]["board"] == "greenhouse:dataannotation"
    # Prepared in dry-run only, never submitted; the other job on the board is untouched.
    assert resolver_on["applied"] == [("dataannotation", "123", True)]
    assert [a["submitted"] for a in result["applied"]] == [False]
    assert "Game Developer" not in {m["title"] for m in result["manual"]}
    cache = json.loads(resolver_on["cache"].read_text())
    assert cache["dataannotation"]["platform"] == "greenhouse"


async def test_unresolved_leads_stay_manual_and_misses_are_cached(net, run_job, resolver_on):
    run, result = await run_job({"sources": "himalayas", "resume_path": resolver_on["resume"]})
    assert run.status == "success", run.error
    assert result["resolved_count"] == 0 and resolver_on["applied"] == []
    assert {m["source"] for m in result["manual"]} == {"himalayas"}
    cache = json.loads(resolver_on["cache"].read_text())
    assert cache and all(not e.get("platform") for e in cache.values())
    # A second run answers from the cache: no ATS board is asked again.
    probes = len(net.hits("greenhouse.io")) + len(net.hits("lever.co"))
    assert probes > 0
    await run_job({"sources": "himalayas", "resume_path": resolver_on["resume"]})
    assert len(net.hits("greenhouse.io")) + len(net.hits("lever.co")) == probes


# ── part 4: Working Nomads ───────────────────────────────────────────────────

_WN_TARGETS = {
    "2086726": "https://career.proxify.io/apply?utm_source=workingnomads",
    "2087124": "https://job-boards.greenhouse.io/acme/jobs/555",
}


def _wn_redirect(request):
    target = _WN_TARGETS.get(str(request.url).rstrip("/").rsplit("/", 1)[-1])
    return httpx.Response(302, headers={"location": target}) if target else httpx.Response(404)


async def test_working_nomads_redirects_become_employer_links_and_ats_jobs(net, run_job, resolver_on):
    net.add("workingnomads.com/api/exposed_jobs", lambda r: httpx.Response(200, json=_fixture("workingnomads.json")))
    net.add("workingnomads.com/job/go/", _wn_redirect)
    net.add("boards-api.greenhouse.io/v1/boards/acme/jobs", lambda r: httpx.Response(200, json={
        "jobs": [{"id": 555, "title": "Senior DevOps Engineer", "location": {"name": "Remote"}}]}))
    run, result = await run_job({"sources": "workingnomads", "resolve_employers": False,
                                 "resume_path": resolver_on["resume"]})
    assert run.status == "success", run.error
    # The redirect that lands on an ATS job is prepared (dry run) like any board ref.
    assert resolver_on["applied"] == [("acme", "555", True)]
    # The redirect to an employer's own page replaces the board link on the lead.
    leads = {m["company"]: m for m in result["manual"]}
    assert leads["Proxify"]["url"].startswith("https://career.proxify.io/")
    assert leads["Proxify"]["source_url"] == "https://www.workingnomads.com/job/go/2086726/"
    # Redirects are read, never followed: one request per listing, nothing on the employer's site.
    assert not net.hits("career.proxify.io") and not net.hits("job-boards.greenhouse.io")
    assert len(net.hits("workingnomads.com/job/go/")) == 6
