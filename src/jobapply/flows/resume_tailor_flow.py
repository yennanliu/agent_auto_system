"""Résumé tailor: job descriptions + a résumé (or a folder of role versions) →
one tailored résumé per job, with a score and suggestions, shown on the Résumés
page. Nothing is submitted anywhere (``side_effects="none"``).

Deterministic funnel: read each posting → pick the résumé version → rewrite and
fact-check (``resume_tailor``) → review by another model. One bad link or one
failed rewrite is reported on its own job and never stops the others.
"""
import json
import os
from datetime import UTC, datetime

from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

from src.automation.flows.base import FlowMixin
from src.automation.flows.utils import kickoff_crew
from src.automation.progress import append_log
from src.jobapply.crews.resume_report_crew.crew import PostingLocatorCrew, ResumeReviewCrew
from src.jobapply.crews.resume_tailor_crew.crew import ResumeTailorCrew
from src.jobapply.flows.greenhouse_apply_flow import _llm_tokens
from src.jobapply.tools import resume_report as rr
from src.jobapply.tools import resume_tailor as rt
from src.jobapply.tools.resume_library import ResumeLibrary, resume_files

LANGUAGES = ("Traditional Chinese", "English")


def _owner_is_trusted(run_id: int) -> bool:
    """May this run read any résumé path? An admin's run, or no run at all (a
    script or an eval on this machine)."""
    from sqlmodel import Session

    from src.database import get_engine
    from src.models import Run, User
    if not run_id:
        return True
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        owner = s.get(User, run.user_id) if run and run.user_id else None
        return bool(owner and owner.is_admin)


def _raw(result) -> str:
    return (result.raw if hasattr(result, "raw") else str(result)) or ""


class ResumeTailorState(BaseModel):
    jobs: str = ""                  # links, one per line, and / or pasted postings between "---" lines
    resume_path: str = ""           # a file, a comma-separated list, or a folder of role versions
    report_language: str = "Traditional Chinese"
    run_id: int = 0
    usage: dict = {}
    llm_provider: str = ""
    llm_model: str = ""
    previous_error: str = ""


class ResumeTailorFlow(FlowMixin, Flow[ResumeTailorState]):

    @start()
    def validate_payload(self):
        st = self.state
        self._check_required("jobs")
        if st.report_language not in LANGUAGES:
            raise ValueError(f"report_language must be one of {list(LANGUAGES)}")
        path = rr.expand_paths(st.resume_path or os.getenv("ATS_RESUME_PATH", "")
                               or os.getenv("GREENHOUSE_RESUME_PATH", ""))
        refusal = rr.path_refusal(path, _owner_is_trusted(st.run_id))
        if refusal:
            raise ValueError(refusal)
        if not resume_files(path):
            raise ValueError("no résumé found: resume_path must be a .pdf / .txt / .md file, or a "
                             "folder of them, on the server")
        st.resume_path = path
        append_log(st.run_id, f"Payload validated — {len(rr.parse_jobs(st.jobs))} job(s)")
        return st.model_dump()

    @listen(validate_payload)
    def execute_tailoring(self, _):
        st = self.state
        warnings: list[str] = []
        library = self._library(warnings)
        jobs = rr.parse_jobs(st.jobs)
        if len(jobs) > rr.MAX_JOBS:
            warnings.append(f"{len(jobs)} jobs given; only the first {rr.MAX_JOBS} were read")
            jobs = jobs[:rr.MAX_JOBS]

        from src.automation.harness.provider import resolve as resolve_llm
        writer, _p, _m = resolve_llm(st.llm_provider or None, st.llm_model or None, temperature=0.2)
        reviewer, reviewer_model, independent = self._reviewer(writer)
        if not independent:
            warnings.append("no second model was available: the scores come from the model that "
                            "wrote the résumés and may be too kind")
        self._llms = [writer] if reviewer is writer else [writer, reviewer]

        entries, errors = [], []
        for index, (job, page) in enumerate(self._pages(jobs)):
            entry = {"index": index, "title": "", "company": "", "url": job["url"], "status": "failed"}
            try:
                entry |= self._posting(job, page, writer)
                self._log(f"[{index + 1}/{len(jobs)}] {entry['title'][:70]}")
                entry |= self._tailor(entry, library, writer, reviewer)
            except ValueError as exc:                       # a reason written for the user
                entry["reason"] = str(exc)[:300]
            except Exception as exc:  # noqa: BLE001 — one job never sinks the run
                errors.append(exc)
                entry["reason"] = f"{type(exc).__name__}: {exc}"[:300]
            if entry["status"] == "failed":
                self._log(f"✗ {(entry['title'] or job['url'] or 'pasted posting')[:80]}: {entry['reason']}")
            entries.append(entry)

        self._count_tokens()
        done = [e for e in entries if e["status"] != "failed"]
        if errors and not done:
            raise errors[-1]                 # e.g. the model is down: the executor falls back
        ready = sum(e["status"] == "tailored" for e in entries)
        parts = [f"{len(entries)} job(s): {ready} résumé(s) tailored"]
        if len(done) > ready:
            parts.append(f"{len(done) - ready} need your review")
        if len(entries) > len(done):
            parts.append(f"{len(entries) - len(done)} failed")
        self._log("Résumé report ready, formatting result...")
        used = {e.get("variant") for e in done}
        return json.dumps({
            "summary": ", ".join(parts) + ".",
            "jobs_found": len(entries), "tailored_count": ready,
            "reviewer_model": reviewer_model, "reviewer_independent": independent,
            "jobs": entries, "warnings": warnings,
            # Every version, used or not: the diff says which one a line came from.
            "resumes": [{"name": v.name, "role": v.role, "used": v.name in used, "text": v.text}
                        for v in library.variants],
        }, ensure_ascii=False)

    # ── steps ────────────────────────────────────────────────────────────────

    def _library(self, warnings: list[str]) -> ResumeLibrary:
        usable = []
        for v in ResumeLibrary.load(self.state.resume_path).variants:
            if not v.text:
                warnings.append(f"{v.name}: no text could be read (a scan, or not .pdf / .txt / .md) — left out")
            elif len(v.text) > rt.MAX_RESUME_CHARS:
                warnings.append(f"{v.name}: {len(v.text)} characters, over the {rt.MAX_RESUME_CHARS} limit — left out")
            else:
                usable.append(v)
        if not usable:
            raise ValueError("no résumé could be used: " + "; ".join(warnings))
        self._log("Résumé versions: " + ", ".join(f"{v.name} ({v.role})" for v in usable))
        return ResumeLibrary(usable)

    def _reviewer(self, writer):
        """``(llm, model, independent)``: another model of the run's provider,
        else the writer itself."""
        from src.automation.harness.provider import fallback_sequence
        from src.automation.harness.provider import resolve as resolve_llm
        provider = self.state.llm_provider or None
        own, *siblings = fallback_sequence(provider, self.state.llm_model or None)
        for model in siblings:
            try:
                llm, _p, used = resolve_llm(provider, model, temperature=0.0)
                return llm, used, True
            except Exception:  # noqa: BLE001 — try the next model
                continue
        return writer, own, False

    def _pages(self, jobs: list[dict]) -> list[tuple[dict, dict | Exception | None]]:
        """Each job with its rendered page (None for a pasted posting, or why
        the page couldn't be read). The browser is closed before any LLM call."""
        if not any(not j["text"] for j in jobs):
            return [(j, None) for j in jobs]
        out: list[tuple[dict, dict | Exception | None]] = []
        self._log("Reading job pages...")
        with rr.PageReader() as reader:
            for job in jobs:
                page: dict | Exception | None = None
                if not job["text"]:
                    self._log(f"  {job['url'][:120]}")
                    try:
                        page = reader.read(job["url"])
                    except ValueError as exc:
                        page = exc
                    except Exception as exc:  # noqa: BLE001 — a page that won't load is one failed job
                        first = (str(exc).splitlines() or [""])[0]
                        page = ValueError(f"the page could not be read ({first[:160]})")
                out.append((job, page))
        return out

    def _posting(self, job: dict, page, llm) -> dict:
        if isinstance(page, Exception):
            raise page
        if page is None:
            lines, title = rr.page_lines(job["text"]), ""
        else:
            found = rr.json_ld_posting(page["json_ld"])
            if found:
                return found
            lines, title = rr.page_lines(page["text"]), page["title"]
            if not lines:
                raise ValueError("the page has no text (it may need a login)")
        try:
            posting = rr.slice_posting(_raw(kickoff_crew(PostingLocatorCrew(llm=llm).crew(), {
                "page_title": title, "url": job["url"], "numbered_page": rr.numbered(lines)})),
                lines, title)
        except ValueError as exc:
            if page is None and len(job["text"]) >= rr.MIN_JD_CHARS:
                posting = {"title": lines[0][:160], "company": ""}
            else:
                notice = rr.closed_notice("\n".join(lines)) if page is not None else ""
                raise ValueError(f'the job looks closed: the page says "{notice}"' if notice
                                 else str(exc)) from None
        if page is None:                     # the user chose this text: keep all of it
            posting["jd"] = job["text"][:rr.MAX_JD_TEXT]
        return posting

    def _tailor(self, entry: dict, library: ResumeLibrary, writer, reviewer) -> dict:
        title, company = entry["title"], entry["company"]
        jd = rt.job_description(rr.job_data(title, company, entry["jd"]))
        variant, why = library.pick(title, jd)
        self._log(f"  résumé version: {variant.name}" + (f" ({why})" if why else ""))
        facts = "\n\n".join(f"[{v.name}]\n{v.text}" for v in library.variants if v is not variant)

        def ask(plan, feedback: str) -> str:
            return _raw(kickoff_crew(ResumeTailorCrew(llm=writer).crew(), {
                "job_title": title, "company": company, "job_description": jd,
                "resume": variant.text, "supplement": facts or "(none)",
                "keywords": ", ".join(plan.supported) or "(none)",
                "avoid": ", ".join(plan.unsupported) or "(none)",
                "feedback": feedback}))

        draft = rr.tailor(ask, variant.text, jd, facts, company, self._log)
        if not draft["text"]:
            raise ValueError("the model returned no résumé")
        review = None
        try:
            review = rr.parse_review(_raw(kickoff_crew(ResumeReviewCrew(llm=reviewer).crew(), {
                "job_title": title, "company": company or "(not named)", "job_description": jd,
                "resume_before": variant.text, "resume_after": draft["text"],
                "language": self.state.report_language,
                "today": datetime.now(UTC).date().isoformat()})), draft["text"])
        except Exception as exc:  # noqa: BLE001 — a missing score must not cost the résumé
            self._log(f"  ⚠ review failed ({type(exc).__name__})")
        out = {"status": "needs_review" if draft["problem"] else "tailored",
               "variant": variant.name, "variant_reason": why, "review": review,
               "metrics": rr.metrics(draft["text"], variant.text, draft["plan"]),
               "restored_lines": draft["restored"], "tailored": draft["text"]}
        if draft["problem"]:
            out["reason"] = f"failed the fact check: {draft['problem']}"[:400]
        m = out["metrics"]
        self._log(f"{'⚠ needs review' if draft['problem'] else '✓ tailored'} — fit "
                  f"{review['fit_score'] if review else '?'}/100, keywords "
                  f"{m['keywords_after']}/{m['keywords_total']}")
        return out

    def _count_tokens(self) -> None:
        # crewai counts per LLM object, cumulatively: read the totals once.
        totals = [t for t in (_llm_tokens(m) for m in self._llms) if t]
        self.state.usage = {"prompt_tokens": sum(t[0] for t in totals),
                            "completion_tokens": sum(t[1] for t in totals)}
