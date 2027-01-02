"""Résumé tailoring across every apply type: the switches, and what each site is given."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from src import settings_store
from src.automation import spec
from src.jobapply.flows import ats_apply_flow, greenhouse_apply_flow
from src.jobapply.tools import job_resumes as jr
from src.jobapply.tools.resume_tailor import Tailor

CV = """Ada Lovelace
ada@example.com | +44 20 7946 0958

EXPERIENCE
Senior Engineer, Acme (2019 - 2024)
- Built Python services on Kubernetes
- Organised the team library
- Ran PostgreSQL for 3 products

SKILLS
Python, Kubernetes, PostgreSQL"""
JD = ("Requirements\n- Python services in production\n- Kubernetes and PostgreSQL\n"
      "We run Python on Kubernetes with PostgreSQL behind it, for many customers.")
JOB = {"job_id": "77", "title": "Python Engineer", "company": "Initech"}


@pytest.fixture
def store(monkeypatch):
    import src.database as db
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                        poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(db, "engine", eng)


@pytest.fixture
def cv(tmp_path):
    path = tmp_path / "cv.txt"
    path.write_text(CV, encoding="utf-8")
    return str(path)


def _resumes(cv, rewrite=lambda text, job, supplement="": text, log=lambda _m: None):
    return jr.JobResumes(Tailor(rewrite=rewrite, read_pdf=lambda _p: ""), cv, {}, log)


# ── the switches ─────────────────────────────────────────────────────────────

def test_every_apply_type_has_a_switch():
    applies = {jt for jt, s in spec.REGISTRY.items()
               if (s.flow_module or "").startswith("src.jobapply.") and jt != "resume_tailor"}
    assert applies == {t["job_type"] for t in spec.resume_tailor_targets()}


def test_every_platform_ats_apply_applies_to_has_a_switch():
    from src.jobapply.tools import ats_apply_tool
    applies = {p for p, a in ats_apply_tool._adapters().items() if a.can_apply}
    parts = {t["part"] for t in spec.resume_tailor_targets() if t["part"]}
    assert applies <= parts


def test_types_start_off_and_platforms_follow_their_type(store):
    on = settings_store.get_resume_tailor()
    assert not any(v for k, v in on.items() if ":" not in k)
    assert all(v for k, v in on.items() if ":" in k)
    settings_store.set_resume_tailor({"seek_apply": True})
    assert settings_store.resume_tailor_on("seek_apply")
    assert not settings_store.resume_tailor_on("linkedin_apply")
    with pytest.raises(ValueError, match="nope"):
        settings_store.set_resume_tailor({"nope": True})


def test_manifest_overlay_never_changes_the_registry(store):
    settings_store.set_resume_tailor({"ats_apply": True})
    entry = next(e for e in settings_store.with_tailor_defaults(spec.manifest())
                 if e["job_type"] == "ats_apply")
    assert entry["tailor_default"] is True
    assert next(f for f in entry["fields"] if f["name"] == "tailor_resume")["default"] is True
    assert next(f for f in spec.REGISTRY["ats_apply"].fields if f.name == "tailor_resume").default is False


@pytest.mark.parametrize("asked, switch, want", [
    (None, False, False), (None, True, True), (False, True, False), (True, False, True)])
def test_the_runs_own_choice_beats_the_switch(store, asked, switch, want):
    settings_store.set_resume_tailor({"tw104_apply": switch})
    state = SimpleNamespace(tailor_resume=asked, tailor_job_type="tw104_apply")
    assert greenhouse_apply_flow.tailoring_on(state) is want


def _flow_states():
    import importlib
    for t in spec.resume_tailor_targets():
        if not t["part"]:
            s = spec.REGISTRY[t["job_type"]]
            flow = getattr(importlib.import_module(s.flow_module), s.flow_class)
            yield t["job_type"], type(flow().state)


def test_every_flow_state_asks_its_own_switch():
    for job_type, state in _flow_states():
        assert state.tailor_job_type == job_type
        assert state.model_fields["tailor_resume"].default is None, job_type
        assert "resume_path" in state.model_fields, job_type


def test_platform_switch(store):
    settings_store.set_resume_tailor({"ats_apply:lever": False})
    on = ats_apply_flow.tailor_switch()
    assert on("ashby") and not on("lever") and on("a_plugin")
    only = ats_apply_flow.tailor_switch("Lever, workday")      # the run's list wins
    assert only("lever") and not only("ashby")


def test_no_llm_or_no_resume_means_no_tailoring(store, monkeypatch, cv):
    monkeypatch.setattr(greenhouse_apply_flow, "append_log", lambda *_a: None)
    monkeypatch.delenv("ATS_RESUME_PATH", raising=False)
    monkeypatch.delenv("GREENHOUSE_RESUME_PATH", raising=False)
    meter = SimpleNamespace(add=lambda _r: None)
    state = SimpleNamespace(run_id=1, tailor_resume=True, resume_path=cv)
    assert greenhouse_apply_flow.job_resumes(state, lambda: None, meter) is None
    assert greenhouse_apply_flow.job_resumes(state, object, meter) is not None
    state.resume_path = ""
    assert greenhouse_apply_flow.job_resumes(state, object, meter) is None
    state.resume_path, state.tailor_resume = cv, False
    assert greenhouse_apply_flow.job_resumes(state, lambda: pytest.fail("LLM loaded"), meter) is None


# ── JobResumes ───────────────────────────────────────────────────────────────

def test_one_rewrite_per_job_and_none_without_a_description(cv):
    calls = []
    r = _resumes(cv, lambda text, job, supplement="": calls.append(job["id"]) or text)
    assert r.text(JOB, JD) == r.text(JOB, JD) != ""
    assert calls == ["77"]
    assert r.text({**JOB, "job_id": "78"}, "Great job!") == "" and calls == ["77"]


def test_a_failing_rewrite_never_raises(cv):
    def boom(*_a, **_k):
        raise RuntimeError("no quota")
    r = _resumes(cv, boom)
    assert r.text(JOB, JD) == "" and r.pdf(JOB, JD, None) == ""
    assert r.with_highlights("Hello", JOB, JD, 2000) == "Hello"
    assert "Built Python services" in r.facts("Python job", JD)        # the original


def test_the_pdf_name_marks_it_as_this_jobs(cv, monkeypatch):
    seen = []
    monkeypatch.setattr(jr, "tailored_pdf", lambda text, profile, data, bt, tag="": seen.append(
        (profile["first_name"], profile["last_name"], tag)) or "/x.pdf")
    assert _resumes(cv).pdf(JOB, JD, None) == "/x.pdf"
    assert seen == [("Ada", "Lovelace", "ref77")]


def test_highlights_are_the_bullets_the_posting_asks_for(cv):
    out = _resumes(cv).with_highlights("Dear team", JOB, JD, 2000)
    assert out.startswith("Dear team\n\n" + jr.HIGHLIGHTS_HEADING)
    assert "- Built Python services on Kubernetes" in out and "library" not in out


def test_highlights_fit_the_limit_and_never_cut_the_letter(cv):
    letter = "x" * 1950
    assert _resumes(cv).with_highlights(letter, JOB, JD, 2000) == letter
    one = _resumes(cv).with_highlights("x" * 1900, JOB, JD, 2000)
    assert one.startswith("x" * 1900) and len(one) <= 2000


def test_proposal_facts_carry_no_contact_details(cv):
    facts = _resumes(cv).facts("Python job", JD)
    assert "ada@example.com" not in facts and "7946" not in facts
    assert "2019 - 2024" in facts and "Ada Lovelace" in facts


# ── ats_apply: the runner swaps the file ─────────────────────────────────────

class _Adapter:
    swaps_resume_file = True

    def __init__(self, jd=JD):
        self.jd = jd

    def description(self, _client, _job):
        if isinstance(self.jd, Exception):
            raise self.jd
        return self.jd


def _swap(monkeypatch, adapter, tailor=lambda _d: "text", kind="file"):
    from src.jobapply.tools import ats_apply_tool as ats
    monkeypatch.setattr(ats, "tailored_pdf", lambda text, *_a: f"/made/{text}.pdf")
    page = SimpleNamespace(context=SimpleNamespace(browser=SimpleNamespace(browser_type=None)))
    answers = [{"kind": kind, "value": "/cv.pdf"}, {"kind": "file", "value": "/letter.pdf"}]
    out = ats.use_tailored_resume(adapter, None, page, {**JOB, "platform": "ashby", "token": "initech"},
                                  {"resume_path": "/cv.pdf", "tailor_resume": tailor}, answers,
                                  lambda _m: None)
    return out, [a["value"] for a in answers]


def test_runner_swaps_only_the_resume_upload(monkeypatch):
    out, files = _swap(monkeypatch, _Adapter())
    assert out == {"resume_tailored": True, "resume_file": "/made/text.pdf"}
    assert files == ["/made/text.pdf", "/letter.pdf"]


@pytest.mark.parametrize("adapter, tailor, kind, want", [
    (_Adapter(), None, "file", {}),                                     # off
    (_Adapter(), lambda _d: "text", "text", {}),                        # no résumé upload
    (SimpleNamespace(), lambda _d: "text", "file", {}),                 # a plugin adapter
    (_Adapter(""), lambda _d: "text", "file", {"resume_tailored": False}),
    (_Adapter(RuntimeError("x")), lambda _d: "text", "file", {"resume_tailored": False}),
    (_Adapter(), lambda _d: "", "file", {"resume_tailored": False}),    # failed the fact check
])
def test_runner_keeps_the_original_otherwise(monkeypatch, adapter, tailor, kind, want):
    out, files = _swap(monkeypatch, adapter, tailor, kind)
    assert out == want and files == ["/cv.pdf", "/letter.pdf"]


class _Client:
    def __init__(self, data):
        self.data = data

    def get(self, _url, **_k):
        return SimpleNamespace(status_code=200, json=lambda: self.data, raise_for_status=lambda: None)


def test_listing_descriptions_are_kept_for_tailoring():
    from src.jobapply.tools.ats_lever import LeverAdapter
    from src.jobapply.tools.ats_recruitee import RecruiteeAdapter
    from src.jobapply.tools.ats_router import BoardRef
    lever = LeverAdapter()
    jobs = lever.discover(_Client([{
        "id": "1", "text": "Eng", "hostedUrl": "https://jobs.lever.co/acme/1", "categories": {},
        "description": "<p>Intro</p>", "lists": [{"text": "You have", "content": "<li>Go</li>"}]}]),
        BoardRef("lever", "acme"))
    assert lever.description(None, jobs[0]) == "<p>Intro</p>\n<p>You have</p><ul><li>Go</li></ul>"
    rec = RecruiteeAdapter()
    jobs = rec.discover(_Client({"offers": [{
        "slug": "eng", "title": "Eng", "status": "published", "description": "<p>Build</p>",
        "requirements": "<p>Go</p>", "careers_url": "https://acme.recruitee.com/o/eng"}]}),
        BoardRef("recruitee", "acme"))
    assert rec.description(None, jobs[0]) == "<p>Build</p>\n<p>Go</p>"
    assert rec.description(None, {"job_id": "other"}) == ""


def test_smartrecruiters_description_leaves_the_company_blurb_out():
    from src.jobapply.tools.ats_smartrecruiters import posting_description
    text = posting_description({"jobAd": {"sections": {
        "companyDescription": {"title": "Us", "text": "<p>Blurb</p>"},
        "jobDescription": {"title": "Role", "text": "<p>Build</p>"},
        "qualifications": {"title": "You", "text": "<p>Go</p>"}}}})
    assert "Blurb" not in text and "<p>Build</p>" in text and "<p>Go</p>" in text
    assert posting_description({}) == ""


# ── LinkedIn: description lookup ─────────────────────────────────────────────

def test_linkedin_description_costs_one_budgeted_request(mocker):
    from src.jobapply.tools import linkedin_postings as lp
    spend = mocker.patch.object(lp.pacing, "spend")
    get = mocker.patch.object(lp, "_posting_json", return_value=json.dumps(
        {"data": {"description": {"text": " Build things "}}}))
    assert lp.fetch_description(mocker.Mock(), "1", lambda _m: None) == "Build things"
    assert spend.call_count == 1
    get.side_effect = RuntimeError("HTTP 500")
    assert lp.fetch_description(mocker.Mock(), "1", lambda _m: None) == ""
    get.side_effect = lp.pacing.LinkedInStop("restricted")
    with pytest.raises(lp.pacing.LinkedInStop):
        lp.fetch_description(mocker.Mock(), "1", lambda _m: None)


# ── 104: highlights in the letter ────────────────────────────────────────────

class _Box:
    def __init__(self, text):
        self.text = text

    def input_value(self, timeout=None):
        return self.text

    def fill(self, text, timeout=None):
        self.text = text


def test_104_adds_to_the_letter_already_in_the_form(mocker, cv):
    from src.jobapply.tools import tw104_apply_tool as t
    box = _Box("系統預設的信")
    mocker.patch.object(t, "_first_visible", return_value=box)
    warnings = []
    assert t._add_highlights(None, JOB, JD, _resumes(cv), lambda _m: None, warnings) is True
    assert box.text.startswith("系統預設的信\n\n") and "Python services" in box.text
    before = box.text = "只有信"
    assert t._add_highlights(None, JOB, "", _resumes(cv), lambda _m: None, warnings) is False
    assert box.text == before and warnings == []


def test_104_missing_letter_box_is_not_an_error(mocker, cv):
    from src.jobapply.tools import tw104_apply_tool as t
    mocker.patch.object(t, "_first_visible", return_value=None)
    assert t._add_highlights(None, JOB, JD, _resumes(cv), lambda _m: None, []) is False


def test_104_answerer_still_builds_from_the_state():
    from src.jobapply.flows import tw104_apply_flow as f
    state = f.TW104ApplyState(keyword="x", candidate_background="Python", tailor_resume=True)
    built = {}

    def fake(facts):
        built.update(vars(facts))
        return None, "fn", None, {}
    old, f.build_llm_callbacks = f.build_llm_callbacks, fake
    try:
        assert f._company_question_answerer(state) == ("fn", {})
    finally:
        f.build_llm_callbacks = old
    assert built["tailor_resume"] is False and built["authorized_countries"] == "Taiwan"


# ── freelance: facts for the writer ──────────────────────────────────────────

def test_proposal_facts_are_added_to_the_background(cv):
    from src.jobapply.flows.freelancer_bids_flow import with_resume
    assert with_resume("I build APIs", None, "t", JD) == "I build APIs"
    out = with_resume("I build APIs", _resumes(cv), "Python job", JD)
    assert out.startswith("I build APIs\n\nRésumé:\n") and "Kubernetes" in out


@pytest.mark.parametrize("on", [True, False])
def test_tasker_writer_gets_the_resume_only_when_on(mocker, cv, on):
    from src.jobapply.flows import tasker_apply_flow as f
    mocker.patch.object(f, "append_log")
    mocker.patch("src.automation.harness.provider.resolve", return_value=(mocker.Mock(), "p", "m"))
    mocker.patch.object(f, "job_resumes", return_value=_resumes(cv) if on else None)
    seen = []
    mocker.patch.object(f, "TaskerProposalCrew")
    mocker.patch.object(f, "kickoff_crew",
                        side_effect=lambda _c, inputs: seen.append(inputs) or SimpleNamespace(raw="ok"))
    mocker.patch.object(f.UsageMeter, "add")

    def run(**kw):
        kw["proposal_fn"]("Python 案件", JD)
        return {"applied": [], "skipped": []}
    mocker.patch.object(f, "run_tasker_apply", side_effect=run)
    f.TaskerApplyFlow().kickoff(inputs={"category_ids": "110", "min_charge": 1000, "max_charge": 2000})
    assert ("Kubernetes" in seen[0]["candidate_resume"]) is on
    assert on or seen[0]["candidate_resume"] == "(none)"


def test_tasker_prompt_has_the_resume_slot():
    from pathlib import Path

    import src.jobapply.crews.tasker_apply_crew.crew as crew
    text = (Path(crew.__file__).parent / "config" / "tasks.yaml").read_text(encoding="utf-8")
    assert "{candidate_resume}" in text
