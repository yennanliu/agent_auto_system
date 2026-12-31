"""resume_tailor: reading postings, tailoring with retries, the checked review, the diff."""
import json

import pytest

from src.automation import spec
from src.jobapply.flows import resume_tailor_flow as flow_mod
from src.jobapply.tools import resume_report as rr
from src.jobapply.tools import resume_tailor as rt

LIBRARY = "tests/fixtures/resume_library"
AI = rt.load_resume_text(f"{LIBRARY}/ai_eng_template.txt")
SWE = rt.load_resume_text(f"{LIBRARY}/swe_template.txt")
JD = ("AI Engineer\nCompany: Clinica\nAbout the role\nBuild LLM agents and RAG in Python on AWS for clinics.\n"
      "Requirements\n- Production Python and LLM agents\n- AWS services at scale\n- A nursing licence\n"
      "- Clear writing for people who do not write software themselves")
TAILORED = AI.replace("AI Engineer |", "AI Engineer (LLM Agents / RAG) |").replace(
    "AI engineer with 7+ years of backend experience, building LLM agents and RAG systems.",
    "Builds LLM agents and RAG systems in Python on AWS; 7+ years of backend experience.").replace(
    "- REST APIs for the payments team handling 2M requests/day\n", "")
REVIEW = {"fit_score": 71, "score_before": 68, "verdict": "Apply.", "suggestions": ["Name the baseline."],
          "requirements": [
              {"requirement": "LLM agents", "status": "met", "evidence": "Added LLM evaluation to CI"},
              {"requirement": "Licence", "status": "missing", "evidence": "none"},
              {"requirement": "Scale", "status": "met", "evidence": "Ran 900 clusters alone"}]}


# ── input ────────────────────────────────────────────────────────────────────

def test_parse_jobs_reads_numbered_links_and_pasted_blocks():
    jobs = rr.parse_jobs("1, https://a.example/1\n2. https://b.example/2\nhttps://a.example/1\n---\n"
                         "Engineer\nsee https://c.example/3 for more\n---\n\n")
    assert [(j["url"], bool(j["text"])) for j in jobs] == [
        ("https://a.example/1", False), ("https://b.example/2", False), ("https://c.example/3", True)]


def test_only_admins_read_paths_outside_the_allowed_roots(tmp_path, monkeypatch):
    inside, outside = tmp_path / "ok", tmp_path / "ok-not"
    for d in (inside, outside):
        d.mkdir()
        (d / "cv.txt").write_text("x")
    (inside / "link.txt").symlink_to(outside / "cv.txt")
    monkeypatch.delenv("RESUME_TAILOR_ROOTS", raising=False)
    assert rr.path_refusal(str(inside), trusted=True) == ""
    assert rr.path_refusal(str(inside / "cv.txt"), trusted=False)
    monkeypatch.setenv("RESUME_TAILOR_ROOTS", str(inside))
    assert rr.path_refusal(str(inside / "cv.txt"), trusted=False) == ""
    assert rr.path_refusal(str(outside / "cv.txt"), trusted=False)       # same prefix, other folder
    assert rr.path_refusal(str(inside / "link.txt"), trusted=False)      # a link out of the folder


# ── reading a posting ────────────────────────────────────────────────────────

def test_json_ld_posting_is_used_when_the_page_embeds_one():
    body = "<p>Build things.</p><ul><li>Python</li></ul>" + "<p>More about the job.</p>" * 12
    blocks = ["not json", json.dumps({"@graph": [{"@type": "Organization"}, {
        "@type": ["JobPosting"], "title": "R&amp;D Engineer", "hiringOrganization": {"name": "Acme"},
        "description": body}]})]
    found = rr.json_ld_posting(blocks)
    assert (found["title"], found["company"]) == ("R&D Engineer", "Acme")
    assert "- Python" in found["jd"] and "<" not in found["jd"]
    assert rr.json_ld_posting([json.dumps({"@type": "JobPosting", "description": "short"})]) is None


def test_slice_posting_returns_the_pages_own_lines_and_no_guessed_names():
    lines = ["Menu", "Other job", *JD.splitlines(), "Footer"]
    got = rr.slice_posting('{"is_job_posting": true, "title": "AI Engineer", "company": "Invented Inc", '
                           f'"start_line": 3, "end_line": {len(lines) - 1}}}', lines)
    assert got == {"title": "AI Engineer", "company": "", "jd": JD}


@pytest.mark.parametrize("answer,why", [
    ("no idea", "could not find"),
    ('{"is_job_posting": false, "start_line": 0, "end_line": 0, "reason": "taken down"}', "taken down"),
    ('{"is_job_posting": true, "start_line": "x", "end_line": 4}', "could not find"),
    ('{"is_job_posting": true, "start_line": 1, "end_line": 1}', "too short"),
])
def test_slice_posting_refuses_a_page_without_a_posting(answer, why):
    with pytest.raises(ValueError, match=why):
        rr.slice_posting(answer, JD.splitlines())


def test_plain_text_survives_the_job_shape():
    text = "Requirements & duties: C++ <5 years, a > b\n" + "- Python\n" * 30
    assert "C++ <5 years, a > b" in rt.job_description(rr.job_data("t", "c", text))


# ── tailoring ────────────────────────────────────────────────────────────────

def _tailor(answers, facts=SWE):
    answers, asked = list(answers), []

    def ask(_plan, feedback):
        asked.append(feedback)
        out = answers.pop(0)
        if isinstance(out, Exception):
            raise out
        return out
    return rr.tailor(ask, AI, JD, facts), asked


def test_tailor_retries_a_failed_fact_check_with_the_reason():
    got, asked = _tailor([TAILORED.replace("30%", "95%"), TAILORED, TAILORED])
    assert got["problem"] == "" and "95" not in got["text"]
    assert "95" in asked[1]


def test_tailor_returns_the_draft_and_the_problem_when_none_is_safe():
    got, asked = _tailor([TAILORED.replace("7+ years", "19+ years")] * rr.MAX_ATTEMPTS)
    assert "19" in got["problem"] and "19+" in got["text"] and len(asked) == rr.MAX_ATTEMPTS


def test_tailor_keeps_a_safe_draft_when_the_improvement_fails(monkeypatch):
    monkeypatch.setattr(rt, "review", lambda *_a: ["use more keywords"])
    got, asked = _tailor([TAILORED, RuntimeError("503")])
    assert got["problem"] == "" and got["text"].startswith("MEI LIN") and len(asked) == 2


def test_the_fact_check_sees_every_variant_in_full():
    """A cut-off copy of the other versions made the check refuse a true bullet."""
    from src.jobapply.tools.resume_library import MAX_SUPPLEMENT_CHARS
    bullet = "- Migrated billing exports to Parquet, cutting storage by 83%"
    far = "x " * MAX_SUPPLEMENT_CHARS + "\n" + bullet
    got, _ = _tailor([TAILORED.replace("Data Analyst |", f"{bullet}\n\nData Analyst |")] * 3, facts=far)
    assert got["problem"] == "" and "83%" in got["text"]


# ── the review ───────────────────────────────────────────────────────────────

def test_review_evidence_must_be_in_the_resume():
    got = rr.parse_review("```json\n" + json.dumps(REVIEW) + "\n```", TAILORED)
    assert [r["status"] for r in got["requirements"]] == ["met", "missing", "unverified"]
    assert got["requirements"][1]["evidence"] == ""


def test_review_scores_are_clamped_and_garbage_is_none():
    assert rr.parse_review('{"fit_score": 250}', "")["fit_score"] == 100
    assert rr.parse_review('{"fit_score": "high"}', "") is None
    assert rr.parse_review("great résumé!", "") is None


# ── the diff ─────────────────────────────────────────────────────────────────

def test_diff_follows_moved_reworded_borrowed_and_new_lines():
    base = "ANN\n- Built the billing service in Java for 40 teams\n- Ran the on-call rota\n- Wrote docs"
    other = "ANN\n- Moved 20 services to Kubernetes with Terraform"
    new = ("ANN\n- Moved 20 services to Kubernetes with Terraform\n- Ran the on-call rota\n"
           "- Built the billing service in Java and Go for 40 teams\n- Won a prize")
    diff = rr.diff_resume(base, [("infra.pdf", other)], new)
    assert [ln["op"] for ln in diff["lines"]] == ["same", "borrowed", "same", "changed", "new"]
    assert diff["lines"][1]["source"] == "infra.pdf"
    assert [t.strip() for op, t in diff["lines"][3]["segments"] if op == "+"] == ["and Go"]
    assert diff["removed"] == ["- Wrote docs"]


def test_word_diff_rebuilds_both_sides():
    old, new = "cut cost by 30% in 2024", "cutting costs by 30%, in 2024"
    parts = rr.word_diff(old, new)
    assert "".join(t for op, t in parts if op != "+") == old
    assert "".join(t for op, t in parts if op != "-") == new


# ── the flow ─────────────────────────────────────────────────────────────────

class _Reader:
    pages: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def read(self, url):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page


@pytest.fixture
def run(monkeypatch):
    """Kick the real flow off with canned pages and model answers."""
    answers = {"PostingLocatorCrew": '{"is_job_posting": true, "title": "AI Engineer", "company": "Clinica", '
                                     '"start_line": 1, "end_line": 99}',
               "ResumeTailorCrew": TAILORED, "ResumeReviewCrew": json.dumps(REVIEW)}
    seen = []

    def kickoff(crew, inputs):
        seen.append((crew, inputs))
        out = answers[crew]
        if isinstance(out, Exception):
            raise out
        return out
    for name in answers:
        monkeypatch.setattr(flow_mod, name, lambda llm=None, _n=name: type("C", (), {"crew": lambda self: _n})())
    monkeypatch.setattr(flow_mod, "kickoff_crew", kickoff)
    monkeypatch.setattr(flow_mod, "append_log", lambda *_a: None)
    monkeypatch.setattr("src.automation.flows.base.append_log", lambda *_a: None)
    monkeypatch.setattr("src.automation.harness.provider.resolve",
                        lambda p, m, temperature=0: (object(), p, m))
    monkeypatch.setattr(rr, "PageReader", _Reader)

    def go(**inputs):
        out = flow_mod.ResumeTailorFlow().kickoff(inputs={
            "resume_path": LIBRARY, "llm_provider": "gemini", "llm_model": "gemini/gemini-2.5-flash", **inputs})
        return json.loads(getattr(out, "raw", out))
    go.answers, go.seen = answers, seen
    return go


def test_flow_reports_each_job_and_a_bad_link_does_not_stop_the_rest(run, monkeypatch):
    monkeypatch.setattr(_Reader, "pages", {"https://gone.example/1": ValueError("the page answered HTTP 404")})
    result = run(jobs=f"https://gone.example/1\n---\n{JD}")
    gone, ok = result["jobs"]
    assert gone["status"] == "failed" and "404" in gone["reason"]
    assert ok["status"] == "tailored" and ok["title"] == "AI Engineer" and ok["jd"] == JD
    assert ok["variant"] == "ai_eng_template.txt" and ok["review"]["fit_score"] == 71
    assert result["reviewer_independent"] and result["reviewer_model"] != "gemini/gemini-2.5-flash"
    assert [r["name"] for r in result["resumes"] if r["used"]] == ["ai_eng_template.txt"]
    assert spec.REGISTRY["resume_tailor"].validate(result)[0]


def test_flow_quotes_a_closed_postings_own_notice(run, monkeypatch):
    run.answers["PostingLocatorCrew"] = '{"is_job_posting": false, "start_line": 0, "end_line": 0}'
    monkeypatch.setattr(_Reader, "pages", {"https://gone.example/1": {
        "title": "Jobs", "text": "TPU Engineer\nJob not found.\nSearch again", "json_ld": []}})
    result = run(jobs="https://gone.example/1")
    assert "Job not found" in result["jobs"][0]["reason"]
    passed, reason = spec.REGISTRY["resume_tailor"].validate(result)
    assert not passed and "Job not found" in reason


def test_flow_marks_an_unsafe_draft_and_survives_a_failed_review(run):
    run.answers["ResumeTailorCrew"] = TAILORED.replace("7+ years", "19+ years")
    run.answers["ResumeReviewCrew"] = RuntimeError("boom")
    [job] = run(jobs=JD)["jobs"]
    assert job["status"] == "needs_review" and "fact check" in job["reason"] and job["review"] is None


def test_flow_raises_when_the_model_is_down_so_the_executor_can_fall_back(run):
    run.answers["ResumeTailorCrew"] = RuntimeError("503 UNAVAILABLE")
    with pytest.raises(RuntimeError, match="503"):
        run(jobs=JD)


def test_flow_refuses_a_non_admins_path(run, monkeypatch):
    monkeypatch.setattr(flow_mod, "_owner_is_trusted", lambda _rid: False)
    monkeypatch.delenv("RESUME_TAILOR_ROOTS", raising=False)
    with pytest.raises(ValueError, match="only an admin"):
        run(jobs=JD)


# ── the page reader (real Chromium) ──────────────────────────────────────────

def test_reader_refuses_private_addresses():
    reader = rr.PageReader()
    reader._hosts = {}
    for url in ("http://127.0.0.1:8000/api", "http://169.254.169.254/latest", "file:///etc/passwd"):
        with pytest.raises(ValueError, match="link refused"):
            reader.read(url)


def test_diff_joins_a_summary_the_pdf_broke_over_lines():
    summary = "Engineer with ten years of building payment systems for banks and shops across Asia and Europe."
    broken = "ANN LEE\nSUMMARY\n" + summary.replace("banks and", "banks\nand") + "\nSKILLS\n- Java"
    diff = rr.diff_resume(broken, [], f"ANN LEE\nSUMMARY\n{summary}\nSKILLS\n- Java")
    assert {ln["op"] for ln in diff["lines"]} == {"same"} and diff["removed"] == []


def test_identity_takes_the_last_word_as_the_family_name():
    got = rr.identity_of("MEI LING CHEN\nEngineer | (+886) 9\nx@example.com | site")
    assert got == {"first_name": "MEI LING", "last_name": "CHEN", "email": "x@example.com"}


def test_a_duty_copied_from_the_job_fails_the_check():
    """A live run wrote the posting's own "guide engineers" duty as experience."""
    jd = JD + "\n- Guide engineers through ambiguous technical problems and mentor them"
    claim = "- Guide engineers through ambiguous technical problems in Python"
    draft = TAILORED.replace("- Built Python and Java", f"{claim}\n- Built Python and Java")
    assert rr.copied_from_jd(draft, AI, jd) == [claim]
    assert rr.copied_from_jd(draft, f"{AI}\n{claim}", jd) == []       # the candidate's own words
    feedback = []
    got = rr.tailor(lambda _p, f: feedback.append(f) or (draft if len(feedback) == 1 else TAILORED), AI, jd, SWE)
    assert got["problem"] == "" and "Guide engineers" not in got["text"]
    assert "copied from the job description" in feedback[1]


def test_failing_bullets_go_back_to_the_candidates_own_words_at_the_same_employer():
    jd = JD + "\n- Own architecture and production readiness for customer deployments"
    bad = TAILORED.replace(
        "- Built a RAG support assistant (LangGraph, Python) answering 12k+ tickets/month, cutting handling time by 30%",
        "- Own architecture and production readiness for customer deployments: a RAG support assistant "
        "answering tickets")
    bad = bad.replace("Data Analyst |", "- Own architecture and production readiness for customer deployments\n\nData Analyst |")
    got = rr.tailor(lambda _p, _f: bad, AI, jd, SWE)
    assert got["problem"] == "" and got["restored"] == 2
    assert "Own architecture" not in got["text"]
    assert got["text"].count("Built a RAG support assistant") == 1       # restored where it belongs
    rideon = got["text"].split("Rideon")[1].split("Data Analyst")[0]
    assert "RAG" not in rideon                                           # never another employer's work


def test_a_quote_from_two_places_is_verified_part_by_part():
    resume = "SKILLS\n- Programming: Python, Java\n- AI: RAG\n- Cloud: GCP, Docker"

    def status(evidence):
        answer = json.dumps({"fit_score": 70, "requirements": [
            {"requirement": "r", "status": "met", "evidence": evidence}]})
        return rr.parse_review(answer, resume)["requirements"][0]["status"]
    assert status("- Programming: Python, Java\n- Cloud: GCP, Docker") == "met"
    assert status("Python, Java ... GCP, Docker") == "met"
    assert status("- Programming: Python, Java\n- Cloud: Azure") == "unverified"
    assert status("...") == "unverified"


def test_asked_for_words_read_as_a_person_would_list_them():
    jd = "Build/Design automation. We build and design. Frameworks like Lean, Six Sigma, CI/CD, RPA."
    got = rr.asked_not_stated(["Applied", "Build/Design", "CI/CD", "Lean", "RPA", "Sigma", "Six"],
                              jd, "Developer Lead - Applied AI")
    assert sorted(got) == ["CI/CD", "Lean", "RPA", "Six Sigma"]


def test_every_draft_is_told_to_keep_the_evidence_a_job_asks_for():
    seen = []

    def ask(_plan, feedback):
        seen.append(feedback)
        return ""
    rr.tailor(ask, "ANN LEE\nEngineer | 1\na@b.c", "A job", "")
    assert len(seen) == rr.MAX_ATTEMPTS and all(rr.KEEP_EVIDENCE in f for f in seen)


def test_a_mistyped_role_line_goes_back_to_the_bases_own():
    base = ("ANN LEE\nEngineer (AI) | 123\na@b.c | site.example | li.example/ann\nEXPERIENCE\n"
            "AI Engineer | Self-Employed | Taiwan | June 2025 - present\n- Built RAG\n"
            "Engineer | Acme | Japan | 2020 - 2022")
    draft = (base.replace("Self-Employed", "Self-Exployed").replace("2020 - 2022", "2020 - 2023")
             .replace("Engineer (AI) | 123", "Engineer (Cloud) | 123"))
    assert rr.exact_headers(draft, base) == base.replace("Engineer (AI)", "Engineer (Cloud)")
    assert rr.exact_headers(base, base.replace("Engineer | Acme", "Engineer| Acme")) == base    # spacing only
    invented = base + "\nCTO | Globex Corporation | Mars | 1999"
    assert rr.exact_headers(invented, base) == invented      # not ours to fix: the fact check's job


def test_either_or_verbs_of_the_posting_are_not_a_skill():
    jd = "- Build/Design automation. You are designing and building solutions with React/Redux."
    assert rr.asked_not_stated(["Build/Design", "React/Redux"], jd) == ["React/Redux"]


_SOURCE = ("ANN LEE\nEngineer (AI) | 1\na@b.c\n\nSUMMARY\nAI engineer with 8 years building agents\nand full-stack tools.\n\n"
           "EXPERIENCE\nEngineer | Acme | Japan | 2020 - 2022\n- Built RAG with Python")
_LEAD_JD = "Define guidelines for new tools. Lead automation initiatives. Coach engineers. Python."


def _with_summary(summary):
    return _SOURCE.replace("AI engineer with 8 years building agents\nand full-stack tools.", summary)


def test_a_summary_may_not_claim_the_jobs_title_or_duties():
    def why(summary):
        return rr.claimed_from_jd(_with_summary(summary), _SOURCE, _LEAD_JD, "Full Stack Developer Lead")
    assert "full stack developer" in why("Full Stack Developer with 8 years building agents.")
    assert "guidelines" in why("AI engineer defining guidelines and leading initiatives.")
    assert why("AI engineer with 8 years building Python tools and agents.") == ""
    assert why("AI engineer building agents that lead the field.") == ""       # one shared word is chance
    outside = _SOURCE + "\n- Defined guidelines, led initiatives"
    assert rr.claimed_from_jd(outside, _SOURCE, _LEAD_JD) == ""                 # the summary only


def test_a_summary_that_keeps_failing_becomes_the_candidates_own(monkeypatch):
    monkeypatch.setattr(rr.rt, "accept", lambda raw, *a, **k: (raw, ""))
    bad = _with_summary("AI engineer defining guidelines and leading initiatives.")
    got = rr.tailor(lambda _p, _f: bad, _SOURCE, _LEAD_JD, "")
    assert got["problem"] == "" and got["restored"] == 1
    assert "AI engineer with 8 years building agents and full-stack tools." in got["text"]
    assert "guidelines" not in got["text"] and "- Built RAG with Python" in got["text"]


_WORK = ("ANN LEE\nSoftware Engineer (AI) | 1\na@b.c\n\nSUMMARY\nAI engineer with 8 years building agents.\n\nSKILLS\n"
         "- Languages: Python, JavaScript, RxJava\n\nEXPERIENCE\nEngineer | Acme | Japan | 2020 - 2022\n"
         "- Engineered a multi-LLM gateway enabling reusable integrations, raising DAU by 10%\n"
         "- Built a testing platform with RxJava for internal users\n- Built a full-stack workflow in Python")


def test_a_known_tool_may_not_move_to_work_it_was_not_used_for(monkeypatch):
    moved = _WORK.replace("gateway enabling", "gateway using JavaScript, enabling")
    assert [w for w, _u in rr.misplaced_tools(moved, _WORK)] == ["JavaScript"]
    assert rr.misplaced_tools(_WORK.replace("with RxJava", "with Java and RxJava"), _WORK) == []
    assert rr.misplaced_tools(_WORK, _WORK) == []
    monkeypatch.setattr(rr.rt, "accept", lambda raw, *a, **k: (raw, ""))
    got = rr.tailor(lambda _p, _f: moved, _WORK, "A job about Python gateways.", "")
    assert got["problem"] == "" and got["restored"] == 1 and "using JavaScript" not in got["text"]


def test_a_summary_may_not_give_the_candidate_a_new_role():
    def why(role):
        return rr.claimed_from_jd(_WORK.replace("AI engineer with", f"{role} with"), _WORK, "A job.")
    assert "Full Stack and AI Engineer" in why("Full Stack and AI Engineer")
    assert why("Former AI Software Engineer") == ""


_PROVEN = ("ANN LEE\nSoftware Engineer (Backend) | 1\na@b.c\n\nSUMMARY\nSoftware Engineer with 8 years of experience. "
           "Expert in distributed systems.\n\nSKILLS\n- Languages: Python, Java\n- AI: LLM\n\nEXPERIENCE\n"
           "AI Engineer | Acme | Japan | 2020 - 2022\n- Tuned Postgres and Flink\n- Built data access layers\n"
           "Engineer | Globex | Japan | 2018 - 2020\n- Ran Flink jobs with Java")
_DB_JD = "You own database reliability and query performance tuning. Postgres, Flink, Java, Large Language Model work."


def test_expert_in_needs_more_than_one_bullet_or_the_postings_words():
    def why(claim):
        return rr.claimed_from_jd(_PROVEN.replace("distributed systems", claim), _PROVEN, _DB_JD)
    assert "Postgres" in why("Postgres and Java")                   # one bullet of one job
    assert why("Flink, Java, and distributed systems") == ""        # two employers; SKILLS
    assert "reliability" in rr.unproven_expertise(        # a word no résumé has
        _PROVEN.replace("distributed systems", "database reliability"), _PROVEN, _DB_JD)
    # The candidate's own words, paired up the posting's way: once is chance.
    own = f"{_PROVEN}\n- Reduced query time; raised performance; improved database use and reliability"
    assert rr.unproven_expertise(own.replace("distributed systems", "query performance"), own, _DB_JD) == ""
    assert "query performance" in rr.unproven_expertise(
        own.replace("distributed systems", "database reliability and query performance"), own, _DB_JD)
    assert why("Large Language Models") == ""                       # LLM, spelled out
    assert rr.unproven_expertise(_PROVEN, _PROVEN, _DB_JD) == ""


def test_the_headline_says_only_what_the_candidates_own_lines_say():
    def head(line):
        return rr.own_headline(_PROVEN.replace("Software Engineer (Backend) | 1", line), _PROVEN, _PROVEN).splitlines()[1]
    assert head("Software Engineer (Python / Workspaces & Permissions) | 1") == "Software Engineer (Python) | 1"
    assert head("Software Engineer (Workspaces) | 1") == "Software Engineer (Backend) | 1"
    assert head("AI Agent Engineer (Backend) | 1") == "AI Engineer (Backend) | 1"
    assert head("Data Scientist (Java) | 1") == "Software Engineer (Java) | 1"
    assert head("Senior Software Engineer | 1") == "Senior Software Engineer | 1"
    assert rr.own_headline(_PROVEN, _PROVEN, _PROVEN) == _PROVEN
    assert rr.own_headline("ANN LEE\nSUMMARY\nx", _PROVEN, _PROVEN) == "ANN LEE\nSUMMARY\nx"


def test_a_role_that_is_the_job_stays_in_the_headline_and_summary():
    base = _PROVEN.replace("Software Engineer", "Forward Deployed Engineer")
    draft = base.replace("Forward Deployed Engineer", "AI Engineer")
    known = f"{base}\n{_PROVEN}"
    assert rr.own_headline(draft, base, known, "Senior Forward Deployed Engineer - EMEA") == base
    assert rr.own_headline(draft, base, known, "AI Engineer") == draft


def test_a_lower_case_tool_of_the_posting_is_not_a_skill_of_the_candidate():
    jd = "You know scikit-learn, pandas, Python, Machine Learning and Large Language Models."
    draft = _PROVEN.replace("AI: LLM", "AI: scikit-learn, Large Language Models, Python")
    assert rr.borrowed_skills(draft, _PROVEN, jd) == ["scikit-learn"]
    assert rr.borrowed_skills(_PROVEN, _PROVEN, jd) == []
    assert rr.drop_borrowed_skills(draft, _PROVEN, jd) == draft.replace("scikit-learn, ", "")
    text = "SKILLS\n- ML: Python (scikit-learn, pandas), pandas\n- X: pandas"
    assert rr.drop_borrowed_skills(text, "Python", jd).splitlines()[1].startswith("- ML: Python")
    assert "pandas" not in rr.drop_borrowed_skills(text, "Python", jd)


def test_a_summary_copied_from_the_posting_becomes_the_candidates_own(monkeypatch):
    monkeypatch.setattr(rr.rt, "accept", lambda raw, *a, **k: (raw, ""))
    jd = "You run Java and Flink jobs with distributed systems for our data teams."
    bad = _PROVEN.replace("Expert in distributed systems.", "Ran Java and Flink jobs with distributed systems for data.")
    got = rr.tailor(lambda _p, _f: bad, _PROVEN, jd, "")
    assert got["problem"] == "" and got["restored"] == 1 and "Expert in distributed systems." in got["text"]


def test_expertise_in_a_word_only_the_posting_has_is_refused():
    tuned = _PROVEN.replace("distributed systems", "Java performance profiling")
    assert "profiling" in rr.unproven_expertise(tuned, _PROVEN, "Query performance profiling.")


def test_a_side_project_skill_is_stated_but_not_expertise():
    known = _PROVEN.replace("Python, Java", "Python, Java, Go (side projects)")
    assert "side projects" in rr.unproven_expertise(known.replace("distributed systems", "Java and Go"), known, "Go.")
    assert rr.unproven_expertise(known.replace("distributed systems", "Java"), known, "Go.") == ""
    assert rr.borrowed_skills(known.replace("Go (side projects)", "Go"), known, "Go.") == []


def test_a_skill_the_fact_check_would_refuse_is_dropped_not_the_whole_draft():
    draft = _PROVEN.replace("Python, Java", "Java, Git, Python, Prometheus")
    got = rr.drop_borrowed_skills(draft, _PROVEN, "Git and Prometheus.")
    assert got == _PROVEN.replace("Python, Java", "Java, Python")


_VERSIONS = """ANN LEE
SKILLS
- Reliability: On-call, Root-cause Analysis, LLM Evaluation
- Programming: Python (FastAPI), Java, Go (side projects)
- Cloud: AWS (EKS, S3), CI/CD, GitOps (Argo / Flux)

EXPERIENCE
- On-call master for the Super Sale, with enterprise systems and data pipelines
- Explained technical findings to a non-technical team; used pandas and Kafka
"""


@pytest.mark.parametrize("item, skill", [
    ("Java", True), ("Kafka", True), ("pandas", True), ("CI/CD", True), ("Root Cause Analysis", True),
    ("data pipelines", True), ("LLM agents", True), ("LLMs", True), ("AWS", True),
    ("Sales", False), ("Technical", False), ("Enterprise", False), ("side projects", False),
    ("Cause Analysis", False), ("operational efficiency", False), ("Cloud", False), ("Agent", False)])
def test_an_ordinary_word_of_the_posting_is_no_skill(item, skill):
    assert rr.skill_test(_VERSIONS)(item) is skill


def test_noise_leaves_the_skills_lines_and_go_keeps_its_qualifier():
    head = "SKILLS\n"
    for line, want in [
            ("- Other: Enterprise, Sales, side projects, Technical", ""),
            ("- Programming: Java, Go, Python (FastAPI)", "- Programming: Java, Go (side projects), Python (FastAPI)"),
            ("- Programming: Go (side projects), Java", "- Programming: Go (side projects), Java"),
            ("- Languages: Java/Golang, Sales", "- Languages: Java, Golang (side projects)"),
            ("- Java (Go, FastAPI)", "- Java (FastAPI), Go (side projects)"),
            ("- Cloud: Cloud (AWS, S3), GitOps (Argo / Flux)", "- Cloud: AWS, S3, GitOps (Argo / Flux)"),
            ("- AWS, S3, CI/CD, Sales", "- AWS, S3, CI/CD")]:
        assert rr.drop_borrowed_skills(head + line, _VERSIONS, "Sales, Go.") == (head + want).strip()
    assert "side" not in rr.drop_borrowed_skills(head + "- Go, Java", "SKILLS\n- Go, Java", "Go.")
    bullets = "EXPERIENCE\n- Sales, Go, Technical"
    assert rr.drop_borrowed_skills(bullets, _VERSIONS, "Go.") == bullets


def test_a_phrase_of_a_bullet_is_a_keyword_but_not_a_skill_to_list():
    known = _VERSIONS + "\nEngineer | Hooli | Taiwan | 2020 - 2021\n- Built Hooli dashboards\n"
    assert rr.skill_test(known)("data pipelines") and not rr.skill_test(known, phrases=False)("data pipelines")
    iac = "SKILLS\n- Cloud: Infrastructure-as-Code (IaC), AWS"
    assert rr.drop_borrowed_skills(iac, known + "- Ran Infrastructure-as-Code (IaC) changes\n", "IaC.") == iac
    line = "SKILLS\n- Data: Kafka, data pipelines, enterprise systems, Hooli, AWS"
    assert rr.drop_borrowed_skills(line, known, "Kafka.") == "SKILLS\n- Data: Kafka, AWS"


_TOP = "ANN LEE\nAI Engineer (LLM) | (+1) 555 010 9999\nann@example.com | example.com/ann\n\nSUMMARY\nBuilds."


@pytest.mark.parametrize("draft, want", [
    (_TOP, _TOP),
    (_TOP.replace("AI Engineer (LLM) | (+1) 555 010 9999", "AI Engineer"),
     _TOP.replace("AI Engineer (LLM)", "AI Engineer")),
    (_TOP.replace("AI Engineer (LLM) | (+1) 555 010 9999\n", ""), _TOP),
    (_TOP.replace("010 9999", "010 9990"), _TOP),
    (_TOP.replace(" | example.com/ann", ""), _TOP),
    (_TOP.replace("ann@example.com | example.com/ann\n", ""), _TOP)])
def test_a_draft_keeps_every_contact_of_the_template(draft, want):
    assert rr.own_contacts(draft, _TOP) == want


def test_the_writer_is_not_asked_for_words_that_are_no_skill(monkeypatch):
    monkeypatch.setattr(rr.rt, "accept", lambda raw, *a, **k: (raw, ""))
    jd = "Work with Sales and Technical teams. You know Java, Kafka and Sales tools; Technical depth."
    asked = []
    known = _VERSIONS.replace("Super Sale", "Super Sales")
    rr.tailor(lambda plan, _f: asked.append(plan.supported) or known, known, jd, "")
    assert {"Java", "Kafka"} <= set(asked[0]) and "Technical" not in asked[0]


def test_big_data_names_no_tool():
    jd = "Experience with Big Data tools such as Druid."
    assert rr.rt._injected_terms("- Ran Big Data jobs", "- Ran TB-scale data jobs", jd) == []
    assert rr.rt._injected_terms("- Ran Druid jobs", "- Ran TB-scale jobs", jd) == ["Druid"]


def test_another_name_for_a_stated_tool_is_stated():
    known = "SKILLS\n- Data: PostgreSQL, Kubernetes\n- Languages: Python, Go"
    jd = "Requirements: Python, Postgres, k8s, Golang and Redis."
    assert rr.rt.keyword_plan(jd, known).unsupported == ("Redis",)
    assert rr.rt._injected_terms("- Data: Postgres, Golang, Redis", known, jd) == ["Redis"]
    assert not rr.rt._stated("Ready to go, and go again", "Golang")


def test_words_that_are_no_skill_are_neither_listed_nor_reported():
    text = "SKILLS\n- AI: LLM, LLMs, RAG, engineering teams, build workflows, AWS\n- Other: Assistant\n"
    assert rr.tidy_skills(text).splitlines()[1] == "- AI: LLM, RAG, AWS"
    assert rr.asked_not_stated(["Redis", "Berlin", "Computer", "Tuesday"], "Redis in Berlin.") == ["Redis"]


def test_a_job_without_a_title_in_its_embedded_posting_takes_the_pages():
    block = json.dumps({"@type": "JobPosting", "title": "", "description": "Build agents. " * 40})
    job = {"url": "https://a.example/1", "text": ""}
    page = {"title": "Agent Engineer | Acme", "text": "x", "json_ld": [block]}
    assert flow_mod.ResumeTailorFlow()._posting(job, page, None)["title"] == "Agent Engineer | Acme"


def test_a_skill_is_listed_once_per_line():
    text = "SKILLS\n- APIs: Python, Java, Rest, python, Java\n- Cloud: AWS (S3, S3)\n\nEXPERIENCE\n- Did: a, a"
    assert rr.tidy_skills(text) == text.replace("Python, Java, Rest, python, Java", "Python, Java, Rest")


def test_quotes_run_together_are_verified_piece_by_piece():
    known = rr._squash("Built agents in Python for system monitoring.\n- Cut costs by 50% across five teams today")
    assert rr._quoted("Built agents in Python for system monitoring. Cut costs by 50% across five teams", known)
    assert not rr._quoted("Built agents in Python for system monitoring. Led a team of ten people there", known)
    assert not rr._quoted("agents teams", known)
