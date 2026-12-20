"""tailor_resume end to end: flow → LLM crew → guard → runner → planner →
browser filler, and every fallback to the plain file upload.

The browser tests drive real Chromium against a local copy of Greenhouse's
résumé widget ("Attach" file input + an "Enter manually" button that reveals
the ``#resume_text`` textarea) and skip when Chromium isn't installed."""
import pytest

from src.automation.tools import ats_apply_tool as ats
from src.automation.tools import greenhouse_apply_tool as gh
from src.automation.tools.ats_greenhouse import GreenhouseAdapter
from src.automation.tools.resume_tailor import Tailor

RESUME = """Ada Lovelace
ada@example.com

EXPERIENCE
Senior Backend Engineer, Acme (2019-2024)
- Built Go services handling 20000 requests per second
- Led migration to Kubernetes

SKILLS
Go, Python, Kubernetes"""

TAILORED = """Ada Lovelace
ada@example.com

SKILLS
Kubernetes, Go, Python

EXPERIENCE
Senior Backend Engineer, Acme (2019-2024)
- Led migration to Kubernetes
- Built Go services handling 20000 requests per second"""

JOB_DATA = {"title": "Platform Engineer", "company_name": "Figma",
            "content": "&lt;p&gt;Kubernetes, Go&lt;/p&gt;"}


# ── flow → crew → guard ──────────────────────────────────────────────────────

def _kickoff(mocker, flow_path, flow_cls, **inputs):
    captured = {}
    mocker.patch(f"{flow_path}.run_{'greenhouse' if 'greenhouse' in flow_path else 'ats'}_apply",
                 side_effect=lambda **kw: captured.update(kw) or {
                     "applied": [], "skipped": [], "jobs_found": 0, "summary": "none"})
    resolve = mocker.patch("src.automation.harness.provider.resolve",
                           return_value=(object(), "gemini", "gemini/gemini-2.5-flash"))
    flow_cls().kickoff(inputs={"boards": "figma", "first_name": "Ada", "last_name": "Lovelace",
                               "email": "ada@example.com", **inputs})
    return captured, resolve


def _crew_returns(mocker, raw=None, exc=None):
    crew = mocker.patch("src.automation.flows.greenhouse_apply_flow.ResumeTailorCrew")
    kickoff = crew.return_value.crew.return_value.kickoff
    if exc:
        kickoff.side_effect = exc
    else:
        kickoff.return_value = mocker.Mock(raw=raw, usage_metrics=None)
    return kickoff


def _gh_flow(mocker, **inputs):
    from src.automation.flows.greenhouse_apply_flow import GreenhouseApplyFlow
    return _kickoff(mocker, "src.automation.flows.greenhouse_apply_flow", GreenhouseApplyFlow,
                    **inputs)


def test_flow_off_by_default_makes_no_llm_call(mocker):
    captured, resolve = _gh_flow(mocker)
    assert captured["resume_tailor"] is None
    resolve.assert_not_called()


def test_flow_tailors_through_the_crew(mocker):
    kickoff = _crew_returns(mocker, raw=f"```\n{TAILORED}\n```")
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_DATA) == TAILORED
    inputs = kickoff.call_args.kwargs["inputs"]
    assert inputs["job_title"] == "Platform Engineer" and inputs["company"] == "Figma"
    assert inputs["job_description"] == "Kubernetes, Go" and inputs["resume"] == RESUME


@pytest.mark.parametrize("raw, exc", [
    (TAILORED + "\n- 10 years of Rust", None),      # invented a number → rejected
    ("Ada", None),                                  # truncated answer → rejected
    (None, RuntimeError("provider 500")),           # LLM call failed
    (RESUME, None),                                 # not tailored: handed back unchanged
    (TAILORED.replace("Ada Lovelace", "John Smith")  # not the candidate's résumé
     .replace("ada@", "john@"), None),
])
def test_flow_tailor_returns_empty_so_the_file_is_uploaded(mocker, raw, exc):
    _crew_returns(mocker, raw=raw, exc=exc)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_DATA) == ""


def test_flow_no_job_description_skips_the_llm(mocker):
    kickoff = _crew_returns(mocker, raw=TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, {"title": "X"}) == ""
    kickoff.assert_not_called()


def test_flow_no_llm_available_disables_tailoring(mocker):
    from src.automation.flows.greenhouse_apply_flow import GreenhouseApplyFlow
    captured = {}
    mocker.patch("src.automation.flows.greenhouse_apply_flow.run_greenhouse_apply",
                 side_effect=lambda **kw: captured.update(kw) or {
                     "applied": [], "skipped": [], "jobs_found": 0, "summary": "none"})
    mocker.patch("src.automation.harness.provider.resolve", side_effect=RuntimeError("no key"))
    GreenhouseApplyFlow().kickoff(inputs={"boards": "figma", "first_name": "Ada",
                                          "last_name": "L", "email": "a@x.io",
                                          "tailor_resume": True})
    assert captured["resume_tailor"] is None


def test_ats_flow_wires_tailoring_too(mocker):
    from src.automation.flows.ats_apply_flow import ATSApplyFlow
    _crew_returns(mocker, raw=TAILORED)
    captured, _ = _kickoff(mocker, "src.automation.flows.ats_apply_flow", ATSApplyFlow,
                           tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_DATA) == TAILORED


# ── one corrective retry after the fact check ───────────────────────────────

BORROWED = TAILORED + "\n- Ran MLOps pipelines"      # MLOps: in the JD, not the résumé
JOB_MLOPS = {**JOB_DATA, "content": "&lt;p&gt;Kubernetes, Go, MLOps&lt;/p&gt;"}


def _crew_sequence(mocker, *raws):
    crew = mocker.patch("src.automation.flows.greenhouse_apply_flow.ResumeTailorCrew")
    kickoff = crew.return_value.crew.return_value.kickoff
    kickoff.side_effect = [r if isinstance(r, BaseException)
                           else mocker.Mock(raw=r, usage_metrics=None) for r in raws]
    return kickoff


def _logs(mocker):
    return mocker.patch("src.automation.flows.greenhouse_apply_flow.append_log")


def test_flow_retries_once_with_the_check_result_and_pastes(mocker):
    kickoff = _crew_sequence(mocker, BORROWED, TAILORED)
    log = _logs(mocker)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS) == TAILORED
    first, second = (c.kwargs["inputs"]["feedback"] for c in kickoff.call_args_list)
    assert first == ""
    assert "MLOps" in second and "rejected" in second
    msgs = [c.args[1] for c in log.call_args_list]
    assert any("retrying once" in m and "MLOps" in m for m in msgs)
    assert any(m.startswith("Résumé tailored to") for m in msgs)


def test_flow_retry_that_fails_again_uploads_the_file(mocker):
    kickoff = _crew_sequence(mocker, BORROWED, BORROWED)
    log = _logs(mocker)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS) == ""
    assert kickoff.call_count == 2                       # never a third call
    assert any(c.args[1].startswith("Tailored résumé rejected")
               for c in log.call_args_list)


def test_flow_accepted_first_answer_costs_one_call(mocker):
    kickoff = _crew_sequence(mocker, TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS) == TAILORED
    assert kickoff.call_count == 1


def test_flow_llm_error_is_not_retried(mocker):
    kickoff = _crew_sequence(mocker, RuntimeError("provider 500"), TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS) == ""
    assert kickoff.call_count == 1


def test_retry_inside_a_resume_library_keeps_the_supplement(mocker):
    kickoff = _crew_sequence(mocker, BORROWED, TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS, supplement="OTHER VERSION")
    assert [c.kwargs["inputs"]["supplement"] for c in kickoff.call_args_list] == \
        ["OTHER VERSION", "OTHER VERSION"]


def test_flow_generic_rewrite_gets_one_improvement_pass(mocker):
    """Safe but leaves out the job's keywords → one retry naming them; the
    better of the two is pasted."""
    job = {**JOB_DATA, "content": "&lt;p&gt;Run Kubernetes, write Go and Python on "
                                  "PostgreSQL.&lt;/p&gt;"}
    generic = TAILORED.replace("Kubernetes", "containers").replace("Go", "Golang")
    kickoff = _crew_sequence(mocker, generic, TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    assert captured["resume_tailor"].rewrite(RESUME, job) == TAILORED
    retry = kickoff.call_args_list[1].kwargs["inputs"]["feedback"]
    assert "not yet tailored" in retry and "Kubernetes" in retry


def test_task_prompt_placeholders_are_all_supplied(mocker):
    """Every ``{placeholder}`` in tasks.yaml is an input the flow passes: a
    missing one makes crewai raise at kickoff, which the flow turns into
    "keep the file" — tailoring would silently stop for every job."""
    import re
    from pathlib import Path

    import src.automation.crews.resume_tailor_crew.crew as crew_mod
    cfg = (Path(crew_mod.__file__).parent / "config" / "tasks.yaml").read_text(encoding="utf-8")
    wanted = set(re.findall(r"\{(\w+)\}", cfg))
    kickoff = _crew_sequence(mocker, TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    captured["resume_tailor"].rewrite(RESUME, JOB_DATA)
    assert wanted == set(kickoff.call_args.kwargs["inputs"])


def test_real_crew_interpolates_the_flow_inputs(mocker):
    """The real Crew/Task objects (no LLM call) accept exactly what the flow
    sends — including the keyword plan and the retry note."""
    from src.automation.crews.resume_tailor_crew.crew import ResumeTailorCrew
    kickoff = _crew_sequence(mocker, TAILORED + "\n- Ran MLOps pipelines", TAILORED)
    captured, _ = _gh_flow(mocker, tailor_resume=True)
    captured["resume_tailor"].rewrite(RESUME, JOB_MLOPS)
    for call in kickoff.call_args_list:
        task = ResumeTailorCrew(llm=None).crew().tasks[0]
        task.interpolate_inputs_and_add_conversation_history(call.kwargs["inputs"])
        assert "Platform Engineer at Figma" in task.description
        assert "{" not in task.description
    retry = kickoff.call_args_list[1].kwargs["inputs"]
    assert "Kubernetes" in retry["keywords"] and "MLOps" in retry["avoid"]


# ── scanned PDF → the run's LLM reads it ─────────────────────────────────────

def test_flow_read_pdf_attaches_the_file_to_the_llm_call(mocker, tmp_path):
    from crewai_files import PDFFile
    llm = mocker.Mock()
    llm.call.return_value = RESUME
    mocker.patch("src.automation.harness.provider.resolve",
                 return_value=(llm, "gemini", "gemini/gemini-2.5-flash"))
    captured = {}
    mocker.patch("src.automation.flows.greenhouse_apply_flow.run_greenhouse_apply",
                 side_effect=lambda **kw: captured.update(kw) or {
                     "applied": [], "skipped": [], "jobs_found": 0, "summary": "none"})
    from src.automation.flows.greenhouse_apply_flow import GreenhouseApplyFlow
    GreenhouseApplyFlow().kickoff(inputs={"boards": "figma", "first_name": "Ada",
                                          "last_name": "L", "email": "a@x.io",
                                          "tailor_resume": True})
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4")
    assert captured["resume_tailor"].read_pdf(str(cv)) == RESUME
    [msg] = llm.call.call_args.args[0]
    assert isinstance(msg["files"]["resume"], PDFFile) and "verbatim" in msg["content"]
    llm.call.return_value = "NO_DOCUMENT"
    assert captured["resume_tailor"].read_pdf(str(cv)) == ""


@pytest.mark.parametrize("make_llm, block", [
    (lambda: __import__("crewai").LLM(model="gemini/gemini-2.5-flash", api_key="x"), "inlineData"),
    (lambda: __import__("src.automation.harness.provider", fromlist=["_anthropic_llm"])
        ._anthropic_llm("claude-haiku-4-5-20251001", "x", 0.2), "document"),
])
def test_crewai_turns_our_pdf_message_into_a_document_block(make_llm, block, tmp_path, monkeypatch):
    """Offline drift check on crewai's file formatting (no request is sent):
    the message read_pdf() builds reaches Gemini / Claude as a PDF block."""
    from crewai_files import PDFFile

    from tests.unit.test_resume_tailor import _pdf_with_text
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(_pdf_with_text(""))
    [msg] = make_llm()._process_message_files(
        [{"role": "user", "content": "read", "files": {"resume": PDFFile(source=str(cv))}}])
    assert any(block in b or b.get("type") == block for b in msg["content"])


def test_runner_scanned_pdf_read_by_llm_then_pasted(tmp_path, mocker):
    from tests.unit.test_resume_tailor import _pdf_with_text
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(_pdf_with_text(""))
    sent = []
    mocker.patch("playwright.sync_api.sync_playwright")
    mocker.patch.object(ats, "launch_browser")
    mocker.patch.object(gh, "_apply_to_job", side_effect=lambda _p, job, answers, *_a: sent.append(
        answers) or {**job, "status": "prepared", "submitted": False})
    mocker.patch.dict("os.environ", {"GREENHOUSE_LEDGER": str(tmp_path / "gh.json")})
    client = _Client({
        "/figma/jobs": {"jobs": [{"id": 7, "title": "Platform Engineer",
                                  "company_name": "Figma", "location": {"name": "Remote"}}]},
        "/figma/jobs/7": {**JOB_DATA, "location": {"name": "Remote"}, "questions": [_RESUME_Q]},
    })
    tailor = Tailor(rewrite=lambda r, j: r.upper(), read_pdf=lambda path: RESUME)
    ats.run_ats_apply(boards="greenhouse:figma", first_name="Ada", last_name="Lovelace",
                      email="ada@example.com", resume_path=str(cv), client=client,
                      ledger_path=str(tmp_path / "ats.json"),
                      adapters={"greenhouse": GreenhouseAdapter()}, resume_tailor=tailor)
    assert [(a["field"], a["value"]) for a in sent[0]] == [("resume_text", RESUME.upper())]


# ── runner → planner, through the multi-ATS Greenhouse adapter ───────────────

class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, **_kw):
        for key, val in self.routes.items():
            if url.split("?")[0].endswith(key):
                return _Resp(val)
        return _Resp({}, 404)

    def close(self):
        pass


_RESUME_Q = {"label": "Resume/CV", "required": True, "fields": [
    {"name": "resume", "type": "input_file"}, {"name": "resume_text", "type": "textarea"}]}


@pytest.fixture
def ats_run(tmp_path, mocker):
    resume = tmp_path / "cv.txt"
    resume.write_text(RESUME, encoding="utf-8")
    sent = []
    mocker.patch("playwright.sync_api.sync_playwright")
    mocker.patch.object(ats, "launch_browser")
    mocker.patch.object(gh, "_apply_to_job", side_effect=lambda _p, job, answers, *_a: sent.append(
        answers) or {**job, "status": "prepared", "submitted": False})
    client = _Client({
        "/figma/jobs": {"jobs": [{"id": 7, "title": "Platform Engineer",
                                  "company_name": "Figma", "location": {"name": "Remote"}}]},
        "/figma/jobs/7": {**JOB_DATA, "location": {"name": "Remote"}, "questions": [_RESUME_Q]},
    })

    def run(**kw):
        out = ats.run_ats_apply(boards="greenhouse:figma", first_name="Ada", last_name="L",
                                email="a@x.io", resume_path=str(resume), client=client,
                                ledger_path=str(tmp_path / "ats.json"),
                                adapters={"greenhouse": GreenhouseAdapter()}, **kw)
        return out, sent
    mocker.patch.dict("os.environ", {"GREENHOUSE_LEDGER": str(tmp_path / "gh.json")})
    return run


def test_ats_runner_pastes_tailored_resume_on_greenhouse(ats_run):
    out, sent = ats_run(resume_tailor=Tailor(rewrite=lambda r, j: f"{r}\n(for {j['title']})"))
    assert [(a["field"], a["kind"]) for a in sent[0]] == [("resume_text", "paste")]
    assert sent[0][0]["value"].endswith("(for Platform Engineer)")
    assert len(out["applied"]) == 1


def test_ats_runner_falls_back_when_tailoring_fails(ats_run):
    def boom(_r, _j):
        raise RuntimeError("provider 500")
    out, sent = ats_run(resume_tailor=Tailor(rewrite=boom))
    assert [(a["field"], a["kind"]) for a in sent[0]] == [("resume", "file")]
    assert len(out["applied"]) == 1


# ── the browser filler, against a real page ──────────────────────────────────

_FORM = """<!doctype html><form>
<div role="group">
  <input id="resume" type="file" class="visually-hidden">
  <button type="button" data-testid="resume-text"
          onclick="document.getElementById('resume_text').hidden = false">Enter manually</button>
  <textarea id="resume_text" hidden></textarea>
</div></form>"""
_FORM_NO_PASTE = '<!doctype html><form><input id="resume" type="file"></form>'


@pytest.fixture(scope="module")
def browser_page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 — CI has no Chromium
            pytest.skip(f"Chromium unavailable: {exc}")
        yield browser.new_page()
        browser.close()


def _answers(resume_file):
    return [{"field": "resume_text", "kind": "paste", "value": TAILORED, "label": "Resume/CV",
             "fallback": {"field": "resume", "kind": "file", "value": str(resume_file),
                          "label": "Resume/CV"}}]


def test_browser_enter_manually_then_paste(browser_page, tmp_path):
    cv = tmp_path / "cv.txt"
    cv.write_text(RESUME, encoding="utf-8")
    browser_page.set_content(_FORM)
    answers = _answers(cv)
    assert gh._fill_form(browser_page, answers, lambda _m: None) == []
    assert browser_page.locator("#resume_text").input_value() == TAILORED
    assert browser_page.locator("#resume").evaluate("e => e.files.length") == 0
    assert answers[0]["kind"] == "paste"


def test_browser_without_paste_option_uploads_file(browser_page, tmp_path):
    cv = tmp_path / "cv.txt"
    cv.write_text(RESUME, encoding="utf-8")
    browser_page.set_content(_FORM_NO_PASTE)
    answers = _answers(cv)
    assert gh._fill_form(browser_page, answers, lambda _m: None) == []
    assert browser_page.locator("#resume").evaluate("e => e.files[0].name") == "cv.txt"
    assert answers[0]["kind"] == "file"


# ── live: does the real model produce a tailored résumé that passes the guard? ─
# Through the flow's own callback (real prompt, keyword plan, guard, review and
# retry) on a résumé library shaped like a real one: three role variants with
# duplicated bullets and metrics spread across them.

from pathlib import Path  # noqa: E402

LIBRARY = Path(__file__).parents[1] / "fixtures" / "resume_library"

# Each JD asks for things the candidate has AND things she doesn't (Go,
# Redis, PyTorch, Datadog, …) — the rewrite must use the first, never the second.
LIVE_JDS = {
    "backend": ("Senior Backend Engineer, Payments", "<p>Design distributed systems in "
                "Java and Python on AWS. You will run Kafka and Spark pipelines, deploy on "
                "Kubernetes with Terraform, and own REST APIs. Experience with Go, Redis and "
                "PostgreSQL is a plus.</p>"),
    "ai": ("AI Engineer, LLM Platform", "<p>Build LLM agents and RAG systems in Python "
           "with LangGraph, ship LLM evaluation in CI, and serve models on AWS. Experience "
           "with PyTorch, vLLM and fine-tuning is a plus.</p>"),
    "sre": ("Site Reliability Engineer", "<p>Run Kubernetes (EKS) and Terraform on AWS, "
            "own monitoring with Prometheus and Grafana, cut incident detection time and "
            "on-call pages. Experience with Datadog, Go and Ansible is a plus.</p>"),
}


@pytest.mark.e2e
@pytest.mark.parametrize("jd_name", list(LIVE_JDS))
@pytest.mark.parametrize("provider, model", [("gemini", "gemini/gemini-2.5-flash"),
                                             ("openai", "gpt-4o-mini")])
def test_live_llm_really_tailors_the_resume(provider, model, jd_name, monkeypatch, tmp_path):
    """Opt-in (needs the provider's API key; 1–2 small calls per case):
    ``uv run pytest tests/integration/test_resume_tailor_integration.py -m e2e``"""
    from src.automation.flows import greenhouse_apply_flow as flow
    from src.automation.harness.provider import resolve
    from src.automation.tools import resume_tailor as rt
    from src.automation.tools.resume_library import ResumeLibrary
    try:
        resolve(provider, model, temperature=0.2)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"{provider} unavailable: {exc}")
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(tmp_path))
    logs: list[str] = []
    monkeypatch.setattr(flow, "append_log", lambda _rid, m: logs.append(m))
    state = flow.GreenhouseApplyState(tailor_resume=True, run_id=1, llm_provider=provider,
                                      llm_model=model, first_name="Mei", last_name="Lin",
                                      email="mei.lin@example.com")
    tailor = flow.build_llm_callbacks(state)[2]
    title, content = LIVE_JDS[jd_name]
    job = {"title": title, "company_name": "Figma", "id": jd_name, "content": content}
    jd = rt.job_description(job)
    library = ResumeLibrary.load(str(LIBRARY))
    variant, _ = library.pick(title, jd)
    base, supplement = variant.text, library.supplement(variant)

    text = tailor.rewrite(base, job, supplement=supplement)
    why = "\n".join(logs)

    # 4. Safe: only the library's facts (re-checked independently here).
    assert text, "fell back to the file:\n" + why
    identity = {"first_name": "Mei", "last_name": "Lin", "email": "mei.lin@example.com"}
    assert rt.accept(text, base, identity, jd, facts=supplement)[1] == "", why
    plan = rt.keyword_plan(jd, f"{base}\n{supplement}")
    assert not [k for k in plan.unsupported if rt._has_word(text, k)], why
    # 2. ATS: the job's supported keywords are in, in the JD's spelling.
    covered, missing = rt.keyword_coverage(text, plan)
    assert len(covered) >= 0.7 * len(plan.supported), f"missing {missing}\n{why}"
    # 1 + 5. Interviewer / STAR: no repeated bullets, metrics kept.
    assert rt.duplicate_bullets(text) == [], text
    assert rt.metric_share(text) >= rt.metric_share(base) - 0.1, text
    # 3. Written for this role: a summary, and not the base handed back.
    assert "SUMMARY" in text.upper() and text != base
