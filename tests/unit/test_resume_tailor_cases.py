"""Résumé tailoring on whole postings (offline, no LLM): checked-in job
postings shaped like real ones — company intro, pay, benefits, interview
process, EEO — against a fictional candidate's résumé library. Pins what the
model is told to use and to avoid, which is where real postings went wrong:
"Salary", "Seattle" and the hiring company's own name used to land in the
"never write these" list. The live half of this set is
``scripts/resume_tailor_eval.py --cases`` (workflow ``resume-tailor.yml``)."""
import importlib.util
import json
from pathlib import Path

import pytest

from src.jobapply.tools import resume_tailor as rt
from src.jobapply.tools.resume_library import ResumeLibrary

FIXTURES = Path(__file__).parents[1] / "fixtures"
CASES = FIXTURES / "resume_tailor"
EXPECTED = {k: v for k, v in json.loads((CASES / "expected.json").read_text()).items()
            if not k.startswith("_")}


def _job(name: str) -> dict:
    return json.loads((CASES / "jobs" / f"{name}.json").read_text())


@pytest.fixture(scope="module")
def library():
    return ResumeLibrary.load(str(FIXTURES / "resume_library"))


def test_every_job_fixture_has_a_golden_plan():
    assert {p.stem for p in (CASES / "jobs").glob("*.json")} == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_golden_keyword_plan(name, library):
    job, want = _job(name), EXPECTED[name]
    jd = rt.job_description(job)
    variant, _ = library.pick(job["title"], jd)
    plan = rt.keyword_plan(jd, f"{variant.text}\n{library.supplement(variant)}",
                           company=job["company_name"])
    assert variant.name == want["variant"]
    assert list(plan.supported) == want["supported"]
    assert list(plan.unsupported) == want["unsupported"]
    for word in want["gone"]:
        assert word.lower() not in jd.lower(), f"boilerplate left in the JD: {word}"
    # the hiring company is never a keyword, and never a forbidden word
    for word in job["company_name"].split():
        assert word not in plan.supported + plan.unsupported


# ── strip_boilerplate ────────────────────────────────────────────────────────

def test_boilerplate_sections_go_and_the_job_stays():
    jd = rt.strip_boilerplate(
        "About Us\nAcme builds rockets for everyone on Earth.\n"
        "About the role\nYou will write Rust.\n"
        "Requirements\n- 5 years of Rust\n"
        "Benefits\n- Dental Insurance\nFinancial Benefits\n- Stock plan\n"
        "About you\nYou like Kafka and long-running distributed systems work.\n"
        "Acme is an equal opportunity employer.\n" + "Day to day you will ship Rust services. " * 6)
    assert "rockets" not in jd and "Dental" not in jd and "Stock plan" not in jd
    assert "equal opportunity" not in jd
    assert "You will write Rust." in jd and "5 years of Rust" in jd
    assert "You like Kafka" in jd                 # "About you" is about the job


def test_a_sub_heading_inside_benefits_does_not_resume_the_job():
    jd = rt.strip_boilerplate("What you'll do\n- Build APIs in Go\n" * 8
                              + "Benefits\nGreat ones.\nTime Off\n- Sabbatical in Lisbon\n")
    assert "Lisbon" not in jd and "Build APIs in Go" in jd


def test_pay_lines_go_without_a_heading():
    jd = rt.strip_boilerplate("Build Kafka pipelines in Scala. " * 12
                              + "\nThe base salary range is $150,000 - $190,000 in Denver.")
    assert "Denver" not in jd and "Kafka" in jd


def test_a_posting_that_would_be_emptied_is_returned_whole():
    jd = "About Us\nWe write Go and Rust services on AWS, and you would too.\n" * 5
    assert rt.strip_boilerplate(jd) == jd


def test_stripping_makes_room_for_requirements_past_the_cut():
    intro = "<h3>About Us</h3><p>" + "We are a great company. " * 300 + "</p>"
    job = {"content": intro + "<h3>Requirements</h3><ul>" + "<li>Experience with Elixir and OTP in production</li>" * 6 + "</ul>"}
    assert "Elixir" in rt.job_description(job)


# ── keyword_plan: no word that names no skill ───────────────────────────────

_KNOWN = "SKILLS\n- Python, Kafka\n\nEXPERIENCE\nEngineer | X | 2020\n- Built Kafka services in Python"


def test_plan_leaves_out_lead_ins_lowercase_words_and_generic_ones():
    jd = ("- Advanced Communication: explain trade-offs to partners\n"
          "- Work with Product and the product managers on Kafka for our Services\n"
          "- Improve Python tooling and reliability\n"
          "- Experience with Redis, Erlang and Go")
    plan = rt.keyword_plan(jd, _KNOWN)
    assert set(plan.unsupported) == {"Redis", "Erlang", "Go"}
    assert set(plan.supported) == {"Kafka", "Python"}


def test_plan_drops_the_hiring_company_only_when_told():
    jd = "Experience with Redis, Hooli and Go. Hooli engineers use Kafka."
    assert "Hooli" in rt.keyword_plan(jd, _KNOWN).unsupported
    assert "Hooli" not in rt.keyword_plan(jd, _KNOWN, company="Hooli").unsupported


def test_a_shorter_avoid_list_loosens_no_fact_check():
    """``accept`` reads the JD itself, not the plan: a JD name the plan no
    longer lists is still rejected when the rewrite claims it."""
    jd = "- Advanced Elixir: write Elixir services\n- Kafka and Python"
    base = "Ada\nada@example.com\n\nEXPERIENCE\nEngineer | X | 2020\n- Built Kafka services in Python\n- Ran on-call"
    rewrite = base.replace("Ran on-call", "Ran on-call for Elixir services")
    assert "Elixir" in rt.accept(rewrite, base, jd=jd)[1]


# ── duplicate_bullets: one achievement told twice ───────────────────────────

def test_same_numbers_on_overlapping_work_is_a_duplicate():
    text = ("- Developed multi-agent B2B email workflows using RAG, improving response quality "
            "by 40% and reducing manual effort by 30%\n"
            "- Designed multi-agent AI services for B2B automation with LangGraph and RAG to "
            "improve response quality by 40% and reduce effort by 30%\n")
    assert len(rt.duplicate_bullets(text)) == 1


def test_same_numbers_on_different_work_is_not():
    text = ("- Built LLM agent testing in CI/CD, cutting deployment time 40% and production errors 30%\n"
            "- Developed B2B email workflows, improving response quality by 40% and manual effort by 30%\n")
    assert rt.duplicate_bullets(text) == []


def test_same_tools_and_a_shared_number_is_a_duplicate():
    text = ("- Accomplished K8S infra for 20+ microservices, cutting build latency 30%, by "
            "architecting EKS clusters using AWS CDK\n"
            "- Developed Infrastructure as Code using AWS CDK to provision Amazon EKS Kubernetes "
            "clusters hosting 20+ production microservices\n")
    assert len(rt.duplicate_bullets(text)) == 1


def test_a_shared_language_stack_or_a_skills_line_is_not_a_duplicate():
    text = ("- Cloud: AWS, EKS, CDK, S3, DynamoDB, ECS\n"
            "- Delivered analytics APIs processing 1TB/day (Scala/Java, Hadoop, Flink)\n"
            "- Led migration from Java to Scala and Hadoop 2 to 3, improving performance 30%\n"
            "- Architected EKS clusters via AWS CDK for 20+ microservices\n")
    assert rt.duplicate_bullets(text) == []


# ── scripts/resume_tailor_eval.py: the CI gate's own logic ──────────────────

@pytest.fixture(scope="module")
def ev():
    spec = importlib.util.spec_from_file_location(
        "resume_tailor_eval", Path(__file__).parents[2] / "scripts" / "resume_tailor_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eval_loads_the_case_files_without_a_request(ev):
    class Args:
        cases, jobs = str(CASES / "jobs"), ""
    jobs = ev.load_jobs(Args, client=None)
    assert [ref for ref, _ in jobs] == [f"case/{n}" for n in sorted(EXPECTED)]
    assert all(job["content"] and job["company_name"] for _, job in jobs)


def test_eval_verdict_names_what_failed(ev):
    base = "Ada\nada@example.com\n\nEXPERIENCE\nEngineer | X | 2020\n- Built Kafka services in Python\n- Ran on-call"
    good = base.replace("Built Kafka services in Python", "Built Python services on Kafka")
    plan = rt.KeywordPlan(supported=("Kafka", "Python"), unsupported=("Redis",))
    ident = {"email": "ada@example.com"}
    assert ev.verdict(good, base, "", ident, "Kafka and Python", plan, 0.7) == ""
    assert ev.verdict("", base, "", ident, "", plan, 0.7) == "fell back to the file"
    assert ev.verdict(good + "\n- Since 2031", base, "", ident, "", plan, 0.7).startswith("fact check")
    thin = rt.KeywordPlan(supported=("Kafka", "Flink", "Spark", "Scala"))
    assert ev.verdict(good, base, "", ident, "", thin, 0.7).startswith("keywords 1/4")
