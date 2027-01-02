import json
import os
import re
from typing import ClassVar

from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

from src import settings_store
from src.automation.flows.base import FlowMixin
from src.automation.flows.utils import UsageMeter, kickoff_crew
from src.automation.flows.utils import parse_json_obj as _parse_json_obj
from src.automation.progress import append_log
from src.jobapply.core.gate import NoJudge, RelevanceGate, report_gate
from src.jobapply.core.planning import is_sensitive
from src.jobapply.core.profile import default_answers, parse_extra_answers
from src.jobapply.crews.greenhouse_answer_crew.crew import AnswerCheckCrew, GreenhouseAnswerCrew
from src.jobapply.crews.greenhouse_relevance_crew.crew import GreenhouseRelevanceCrew
from src.jobapply.crews.resume_tailor_crew.crew import ResumeTailorCrew
from src.jobapply.tools.greenhouse_apply_tool import run_greenhouse_apply
from src.jobapply.tools.job_resumes import JobResumes, default_resume_path
from src.jobapply.tools.resume_library import resume_files
from src.jobapply.tools.resume_tailor import (
    Tailor,
    job_description,
    load_resume_text,
    save_copy,
    tailor_with_checks,
)

# A résumé PDF without a text layer (scanned), transcribed once per run.
_READ_PDF_PROMPT = (
    "Transcribe the attached résumé PDF to plain text, verbatim: every name, "
    "contact detail, employer, title, date, bullet and skill exactly as written, "
    "in reading order, with UPPERCASE section headings and '- ' bullets. Add, "
    "summarise or correct nothing. Output only the transcript. If no document is "
    "attached, reply exactly NO_DOCUMENT."
)


def _truthy(val) -> bool:
    if isinstance(val, str):
        return val.strip().lower() in ("true", "yes", "y", "1", "relevant", "match")
    return bool(val)


def _parse_verdict(text: str) -> dict | None:
    """{"relevant": bool, "reason": str} from LLM text (mirrors the 104 /
    LinkedIn apply flows' parser); None → caller fails open."""
    obj = _parse_json_obj(text, "relevant")
    if obj is not None:
        obj["relevant"] = _truthy(obj["relevant"])
    return obj


def _parse_grounded(text: str) -> tuple[str, str]:
    """``(answer, evidence)`` from {"answer": str, "confident": bool, "evidence":
    str}; ``("", "")`` when the model abstained, wasn't confident, or the output
    is unparseable."""
    obj = _parse_json_obj(text, "answer")
    if obj is None or not _truthy(obj.get("confident", False)):
        return "", ""
    return str(obj.get("answer") or "").strip(), str(obj.get("evidence") or "").strip()


def _parse_answer(text: str) -> str:
    """Just the answer of ``_parse_grounded``."""
    return _parse_grounded(text)[0]


MIN_EVIDENCE_WORDS = 3          # a one-word quote ("Taiwan") decides nothing
MAX_FACTS_CHARS = 24_000        # candidate facts sent with each question
MAX_LLM_ANSWERED = 200          # audit rows kept in a run's result


def _squash(text: str) -> str:
    """Lower-case, quotes and whitespace folded: how evidence is compared."""
    text = (text or "").lower().translate(str.maketrans("‘’“”", "''\"\""))
    return re.sub(r"\s+", " ", text).strip(" .\"'")


def _evidence_found(evidence: str, facts: str) -> bool:
    """Is the model's evidence a passage of the candidate's own facts? Checked
    in code: a model saying "confident" is not proof it read the answer there."""
    ev = _squash(evidence)
    return len(ev.split()) >= MIN_EVIDENCE_WORDS and ev in _squash(facts)


def _parse_check(text: str) -> tuple[bool, str]:
    """``(supported, reason)`` from the checker; anything unparseable is a no."""
    obj = _parse_json_obj(text, "supported")
    if obj is None:
        return False, "the check gave no verdict"
    return _truthy(obj["supported"]), str(obj.get("reason") or "").strip()


def _checker_llm(state, log):
    """The LLM that re-reads a drafted answer: another model of the run's
    provider when it has one (a model checking its own draft tends to agree with
    it), else the run's own model as a last resort. None when none resolves."""
    from src.automation.harness.provider import fallback_sequence
    from src.automation.harness.provider import resolve as resolve_llm
    provider, model = state.llm_provider or None, state.llm_model or None
    own, *siblings = fallback_sequence(provider, model)
    for candidate in (*siblings, own):
        try:
            llm, _p, used = resolve_llm(provider, candidate, temperature=0.0)
        except Exception:  # noqa: BLE001 — try the next model
            continue
        log(f"Screening answers are checked by {used}"
            + ("." if candidate != own else " (the drafting model: no other model available)."))
        return llm
    return None


def _candidate_facts(state, background: str) -> str:
    """Everything the answerer may draw on: the candidate's summary, their saved
    ``keyword: answer`` lines, and (``answer_from_resume``) the résumé text."""
    parts = [background] if background else []
    saved = parse_extra_answers(getattr(state, "extra_answers", "") or "") + default_answers()
    if saved:
        parts.append("Answers the candidate saved (keyword: answer):\n"
                     + "\n".join(f"{k}: {v}" for k, v in saved))
    if getattr(state, "answer_from_resume", False):
        path = (getattr(state, "resume_path", "") or os.getenv("ATS_RESUME_PATH", "")
                or os.getenv("GREENHOUSE_RESUME_PATH", "")).strip()
        texts = [t for t in (load_resume_text(f) for f in resume_files(path)) if t.strip()]
        if texts:
            parts.append("Résumé:\n" + "\n\n".join(texts))
        else:
            append_log(state.run_id, "answer_from_resume is on but no résumé text could be read "
                                     f"('{path or 'unset'}').")
    return "\n\n".join(parts)[:MAX_FACTS_CHARS]


def attach_llm_answers(result: dict, answer_fn) -> dict:
    """Report the screening answerer's work in the run result: ``llm_answered``
    (every answer it wrote, with evidence; ``sensitive`` ones first) so a dry run
    can be read before a submit, and ``llm_declined`` (questions it was asked but
    couldn't answer from the candidate's facts, with its unverified suggestion)
    so the candidate knows which answers to save."""
    if not isinstance(result, dict):
        return result
    answered = getattr(answer_fn, "answered", None)
    if answered:
        answered = sorted(answered, key=lambda a: not a["sensitive"])
        result["llm_answered"] = answered[:MAX_LLM_ANSWERED]
        result["llm_answered_count"] = len(answered)
        result["llm_sensitive_count"] = sum(a["sensitive"] for a in answered)
    declined = getattr(answer_fn, "declined", None)
    if declined:
        result["llm_declined"] = declined[:MAX_LLM_ANSWERED]
        result["llm_declined_count"] = len(declined)
    return result


def _names_unmentioned_employer(question: str, job: dict, background: str) -> bool:
    """True when a question is about this employer ("Why do you want to join
    Figma?") but the candidate's background never mentions it. The answerer
    would otherwise borrow motivation written about a different company, so such
    questions stay unanswered (the job is skipped) without asking the LLM."""
    q, bg = question.lower(), background.lower()
    names = {n.strip().lower() for n in (job.get("company", ""), job.get("token", "")) if len(n.strip()) >= 3}
    return any(n in q for n in names) and not any(n in bg for n in names)


def build_llm_callbacks(state) -> tuple:
    """The optional LLM steps of an apply flow, built from its state:
    ``(relevance_fn, answer_fn, tailor_fn, usage_acc)``. ``relevance_fn`` is
    None unless ``task_filter`` is set; ``answer_fn`` is None unless
    ``candidate_background`` is set or ``answer_from_resume`` found résumé text;
    ``tailor_fn`` is None unless résumé tailoring is on. Shared by the Greenhouse and multi-ATS apply flows; the LLM is resolved
    lazily, so a run using neither makes no LLM call."""
    meter = UsageMeter()

    # The LLM powers two optional steps — the relevance gate and screening
    # answers. It's resolved lazily, so a run using neither makes no LLM call.
    llm_box: dict = {}

    def _get_llm():
        if "llm" not in llm_box:
            llm = None
            try:
                from src.automation.harness.provider import resolve as resolve_llm
                llm, _p, _m = resolve_llm(
                    state.llm_provider or None,
                    state.llm_model or None,
                    temperature=0.2,
                )
            except Exception as exc:  # noqa: BLE001
                llm_box["error"] = exc
                append_log(state.run_id, f"No LLM available ({exc}).")
            llm_box["llm"] = llm
            meter.track(llm)
        return llm_box["llm"]

    # ── Relevance gate (optional second filter before applying) ──
    task_filter = (state.task_filter or "").strip()
    relevance_fn = None
    if task_filter:
        llm = _get_llm()
        if llm is None:
            raise NoJudge(llm_box.get("error"))
        append_log(state.run_id,
                   "Second gate active: filtering jobs by task_filter before applying.")

        def ask_judge(title: str, meta: str) -> str:
            result = kickoff_crew(GreenhouseRelevanceCrew(llm=llm).crew(), {
                "task_filter": task_filter,
                "job_title": title,
                "job_meta": meta,
            })
            meter.add(result)
            return (result.raw if hasattr(result, "raw") else str(result)) or ""

        relevance_fn = RelevanceGate(
            ask_judge, _parse_verdict, lambda m: append_log(state.run_id, m))

    # ── Screening answers (only with the candidate's own background) ──
    # Without background text the model could only invent facts, so the
    # answerer stays off and unanswerable required questions skip the job.
    background = (state.candidate_background or "").strip()
    select_only = (getattr(state, "llm_answer_scope", "") or "all").strip().lower() == "select"
    skip_sensitive = (getattr(state, "llm_sensitive", "") or "answer").strip().lower() == "skip"
    answer_fn = None
    # Saved answers alone don't switch it on: they already answer by keyword.
    facts = _candidate_facts(state, background) \
        if background or getattr(state, "answer_from_resume", False) else ""
    if facts and (background or "Résumé:\n" in facts):
        llm = _get_llm()
        if llm is not None:
            append_log(state.run_id,
                       "Screening answerer active: required questions the rules miss are "
                       "answered from the candidate's own facts"
                       + (" (choice questions only)." if select_only else "."))
            answered: list[dict] = []
            declined: list[dict] = []
            checker_box: dict = {}

            def _check(inputs: dict, answer: str, evidence: str) -> tuple[bool, str]:
                """Fail closed: no checker, or no clear yes, drops the answer."""
                if "llm" not in checker_box:
                    checker_box["llm"] = _checker_llm(state, lambda m: append_log(state.run_id, m))
                    meter.track(checker_box["llm"])
                if checker_box["llm"] is None:
                    return False, "no model available to check the answer"
                try:
                    result = kickoff_crew(
                        AnswerCheckCrew(llm=checker_box["llm"]).crew(),
                        {**inputs, "answer": answer, "evidence": evidence})
                    meter.add(result)
                    return _parse_check((result.raw if hasattr(result, "raw") else str(result)) or "")
                except Exception as exc:  # noqa: BLE001
                    return False, f"the check failed ({exc})"
            asked: dict[tuple, str] = {}    # one LLM call per (company, question, options)
            profile_txt = "\n".join(f"{k}: {v}" for k, v in {
                "name": f"{state.first_name} {state.last_name}".strip(),
                "based in": state.current_location,
                "years of experience": state.years_experience,
                "authorized to work": state.work_authorized,
                "needs visa sponsorship": state.needs_sponsorship,
                "authorized to work only in": state.authorized_countries,
                "citizen of": getattr(state, "citizen_countries", ""),
                "salary expectation": state.salary_expectation,
            }.items() if v not in ("", None))

            def answer_fn(label: str, kind: str, options: list[str], job: dict) -> str:  # noqa: F811
                sensitive = is_sensitive(label)
                row = {"company": job.get("company", ""), "title": job.get("title", ""),
                       "job_id": str(job.get("job_id", "")), "question": label, "kind": kind,
                       "sensitive": sensitive}

                def decline(reason: str, suggestion: str = "") -> str:
                    declined.append({**row, "reason": reason, "suggestion": suggestion})
                    return ""
                if select_only and kind != "select":
                    return decline("free-text answers are off (llm_answer_scope=select)")
                if sensitive and skip_sensitive:
                    return decline("sensitive question, and llm_sensitive=skip")
                if _names_unmentioned_employer(label, job, facts):
                    return decline("asks about this employer, which your background never mentions")
                key = (row["company"], label, tuple(options))
                if key in asked:
                    return asked[key]
                asked[key] = ""
                try:
                    inputs = {
                        "job_title": job.get("title", ""),
                        "company": job.get("company", ""),
                        "job_location": job.get("location", "") or "unspecified",
                        "question": label,
                        "field_kind": "select" if kind == "select" else "free text",
                        "options": "\n".join(f"- {o}" for o in options) or "(free text)",
                        "candidate_profile": profile_txt,
                        "candidate_background": facts,
                    }
                    result = kickoff_crew(GreenhouseAnswerCrew(llm=llm).crew(), inputs)
                    meter.add(result)
                    answer, evidence = _parse_grounded(
                        (result.raw if hasattr(result, "raw") else str(result)) or "")
                    if not answer:
                        return decline("your facts don't answer this")
                    if not _evidence_found(evidence, f"{profile_txt}\n{facts}"):
                        append_log(state.run_id,
                                   f"Screening answer dropped (its evidence isn't in the "
                                   f"candidate's facts): {label[:80]}")
                        return decline("the model's evidence isn't in your facts", answer)
                    supported, why = _check(inputs, answer, evidence)
                    if not supported:
                        append_log(state.run_id, f"Screening answer rejected by the check "
                                                 f"({why[:100]}): {label[:80]}")
                        return decline(f"the check rejected it: {why}", answer)
                    if sensitive:
                        append_log(state.run_id, f"⚠ Sensitive question answered by the LLM — "
                                                 f"review: {label[:80]} → {answer[:60]}")
                    answered.append({**row, "answer": answer, "evidence": evidence})
                    asked[key] = answer
                    return answer
                except Exception as exc:  # noqa: BLE001
                    append_log(state.run_id,
                               f"Screening answerer failed ({exc}); leaving unanswered.")
                    return decline(f"the answerer failed ({exc})")

            answer_fn.answered = answered
            answer_fn.declined = declined

    tailor_fn = build_tailor(state, _get_llm, meter)
    return relevance_fn, answer_fn, tailor_fn, meter.total


def tailoring_on(state) -> bool:
    """Does this run tailor the résumé? Its own ``tailor_resume`` wins; unset, the
    switch for its job type decides (Admin → Résumé tailoring)."""
    asked = getattr(state, "tailor_resume", None)
    if asked is not None:
        return bool(asked)
    job_type = getattr(state, "tailor_job_type", "")
    return bool(job_type) and settings_store.resume_tailor_on(job_type)


def build_tailor(state, get_llm, meter) -> Tailor | None:
    """The run's résumé rewriter, or None when tailoring is off or has no LLM.
    ``get_llm()`` returns the run's LLM or None."""
    if not tailoring_on(state):
        return None
    llm = get_llm()
    if llm is None:
        append_log(state.run_id, "tailor_resume is on but no LLM is available; "
                                 "using the résumé as is.")
        return None
    identity = {k: getattr(state, k, "") for k in ("first_name", "last_name", "email")}

    def rewrite(resume_text: str, job_data: dict, supplement: str = "") -> str:
        title = job_data.get("title") or ""
        jd = job_description(job_data)
        if not jd:
            return ""

        def ask(plan, feedback: str) -> str:
            result = kickoff_crew(ResumeTailorCrew(llm=llm).crew(), {
                "job_title": title, "company": job_data.get("company_name") or "",
                "job_description": jd, "resume": resume_text,
                "supplement": supplement or "(none)",
                "keywords": ", ".join(plan.supported) or "(none)",
                "avoid": ", ".join(plan.unsupported) or "(none)",
                "feedback": feedback,
            })
            meter.add(result)
            return (result.raw if hasattr(result, "raw") else str(result)) or ""

        text = tailor_with_checks(ask, resume_text, jd, supplement, identity,
                                  log=lambda m: append_log(state.run_id, m),
                                  title=title,
                                  company=job_data.get("company_name") or "")
        if text:
            copy = save_copy(text, job_data)
            if copy:
                append_log(state.run_id, f"  tailored copy: {copy}")
        return text

    def read_pdf(path: str) -> str:
        from crewai_files import PDFFile  # crewai[file-processing]
        raw = llm.call([{"role": "user", "content": _READ_PDF_PROMPT,
                         "files": {"resume": PDFFile(source=path)}}])
        text = str(raw or "").strip()
        return "" if "NO_DOCUMENT" in text[:40] else text

    return Tailor(rewrite=rewrite, read_pdf=read_pdf)


def job_resumes(state, get_llm, meter) -> JobResumes | None:
    """Tailored résumés for the sites that don't share the ATS form profile (104,
    LinkedIn, Seek, freelance proposals); None when tailoring is off or can't run."""
    return job_resumes_from(state, build_tailor(state, get_llm, meter))


def job_resumes_from(state, tailor: Tailor | None) -> JobResumes | None:
    """``job_resumes`` for a flow that already has its ``Tailor``."""
    if tailor is None:
        return None
    path = default_resume_path(getattr(state, "resume_path", ""))
    if not resume_files(path):
        append_log(state.run_id, f"⚠ tailor_resume is on but no résumé file was found ('{path or 'unset'}'): "
                                 "set resume_path or ATS_RESUME_PATH. Not tailoring.")
        return None
    append_log(state.run_id, "Résumé tailoring is on.")
    return JobResumes(tailor, path, {k: getattr(state, k, "") for k in ("first_name", "last_name", "email")},
                      lambda m: append_log(state.run_id, m))


def report_tailoring(result: dict, resumes: JobResumes | None) -> None:
    """Put what went wrong while tailoring into the run's ``warnings``."""
    if resumes is not None and resumes.warnings and isinstance(result, dict):
        result["warnings"] = [*(result.get("warnings") or []), *resumes.warnings]


class GreenhouseApplyState(BaseModel):
    boards: str = ""                # board tokens / URLs, comma-separated (required)
    keywords: str = ""              # title filter, comma-separated phrases (blank = all)
    location: str = ""              # job-location filter, comma-separated (blank = any)
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    resume_path: str = ""           # PDF/DOCX on this server (default GREENHOUSE_RESUME_PATH)
    current_location: str = ""      # answers "where are you based?" / location autocomplete
    linkedin_url: str = ""
    github_url: str = ""
    website_url: str = ""
    cover_letter: str = ""          # uploaded as a .txt when the form has a cover-letter field
    years_experience: int = 3
    salary_expectation: str = "70000 SGD / year"
    work_authorized: bool = True
    needs_sponsorship: bool = False
    authorized_countries: str = ""  # e.g. "Taiwan" — country-named questions answer from this
    citizen_countries: str = ""  # citizen / permanent resident: never needs sponsorship there
    school: str = ""                # Education block (boards that require it)
    degree: str = ""                # e.g. "Master's Degree"
    discipline: str = ""
    school_years: str = ""          # e.g. "2011-2013" — Education start / end date year
    current_company: str = ""       # Employment block (boards that require it)
    current_title: str = ""
    current_start: str = ""         # e.g. "2025-06"
    extra_answers: str = ""         # "keyword: answer" lines for recurring custom questions
    # Default answers to recurring screening questions (all editable on the run form).
    current_salary: str = ""        # "last drawn / current salary" — blank leaves it unanswered
    notice_period: str = "1 month"
    languages: str = "English, Chinese"                      # spoken, comma-separated
    programming_languages: str = "Python, Java, JavaScript"  # "Python: Advanced" adds a level
    ai_experience: str = "5 years"  # "describe your experience with AI / LLMs"
    reason_for_leaving: str = "Looking for more challenging opportunities."
    has_criminal_record: bool = False
    candidate_background: str = ""  # enables LLM answers to required screening questions
    answer_from_resume: bool = False  # the answerer also reads the résumé text (on even without a background)
    llm_answer_scope: str = "all"   # "all", or "select" = the LLM only picks among a question's options
    llm_sensitive: str = "answer"   # authorization / pay / dates / licences…: "answer" (flagged) or "skip"
    tailor_resume: bool | None = None  # rewrite the résumé for each job; None = the admin switch
    tailor_job_type: ClassVar[str] = "greenhouse_apply"
    task_filter: str = ""           # optional 2nd gate: LLM relevance filter (nat-lang)
    max_applications: int = 5
    max_per_board: int = 0          # cap per company (0 = no cap)
    max_scans_per_board: int = 0    # jobs examined per company (0 = no cap)
    dry_run: bool = True            # safety: don't click Submit unless explicitly false
    run_id: int = 0
    usage: dict = {}
    llm_provider: str = ""
    llm_model: str = ""
    previous_error: str = ""


class GreenhouseApplyFlow(FlowMixin, Flow[GreenhouseApplyState]):

    @start()
    def validate_payload(self):
        self._check_required("boards", "first_name", "last_name", "email")
        append_log(
            self.state.run_id,
            f"Payload validated — boards '{self.state.boards}', "
            f"keywords '{self.state.keywords or 'any'}', "
            f"location '{self.state.location or 'any'}', "
            f"max {self.state.max_applications} application(s), "
            f"dry_run={self.state.dry_run}",
        )
        return self.state.model_dump()

    @listen(validate_payload)
    def execute_apply(self, _):
        relevance_fn, answer_fn, tailor_fn, usage_acc = build_llm_callbacks(self.state)

        result = run_greenhouse_apply(
            boards=self.state.boards,
            keywords=self.state.keywords,
            location=self.state.location,
            first_name=self.state.first_name,
            last_name=self.state.last_name,
            email=self.state.email,
            phone=self.state.phone,
            resume_path=self.state.resume_path,
            current_location=self.state.current_location,
            linkedin_url=self.state.linkedin_url,
            github_url=self.state.github_url,
            website_url=self.state.website_url,
            cover_letter=self.state.cover_letter,
            years_experience=self.state.years_experience,
            salary_expectation=self.state.salary_expectation,
            work_authorized=self.state.work_authorized,
            needs_sponsorship=self.state.needs_sponsorship,
            authorized_countries=self.state.authorized_countries,
            citizen_countries=self.state.citizen_countries,
            school=self.state.school, degree=self.state.degree, discipline=self.state.discipline,
            school_years=self.state.school_years,
            current_company=self.state.current_company, current_title=self.state.current_title,
            current_start=self.state.current_start,
            extra_answers=self.state.extra_answers,
            current_salary=self.state.current_salary,
            notice_period=self.state.notice_period,
            languages=self.state.languages,
            programming_languages=self.state.programming_languages,
            ai_experience=self.state.ai_experience,
            reason_for_leaving=self.state.reason_for_leaving,
            has_criminal_record=self.state.has_criminal_record,
            max_applications=self.state.max_applications,
            max_per_board=self.state.max_per_board,
            max_scans_per_board=self.state.max_scans_per_board,
            dry_run=self.state.dry_run,
            relevance_fn=relevance_fn,
            answer_fn=answer_fn,
            resume_tailor=tailor_fn,
            log=lambda m: append_log(self.state.run_id, m),
        )

        attach_llm_answers(result, answer_fn)
        report_gate(result, relevance_fn)
        self.state.usage = usage_acc
        append_log(self.state.run_id, "Greenhouse apply run complete, formatting result...")
        return json.dumps(result, ensure_ascii=False)
