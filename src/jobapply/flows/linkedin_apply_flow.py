import json
from typing import ClassVar

from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

from src.automation.flows.base import FlowMixin
from src.automation.flows.utils import UsageMeter, kickoff_crew, parse_verdict
from src.automation.progress import append_log
from src.jobapply.core.gate import NoJudge, RelevanceGate, report_gate
from src.jobapply.crews.linkedin_keyword_crew.crew import LinkedInKeywordCrew
from src.jobapply.crews.linkedin_relevance_crew.crew import LinkedInRelevanceCrew
from src.jobapply.flows.greenhouse_apply_flow import job_resumes, report_tailoring
from src.jobapply.tools.linkedin_apply_tool import (
    MAX_SEARCH_TERMS,
    run_linkedin_apply,
    split_keywords,
)

# How many LLM-suggested search terms `expand_keywords` may add on top of the
# user's own. Each extra term can cost up to `max_pages` listing pages.
MAX_EXPANDED_TERMS = 3


_TRUTHY = ("true", "yes", "y", "1", "relevant", "match")


def _parse_verdict(text: str) -> dict | None:
    """{"relevant": bool, "reason": str} from LLM text; None → caller fails open."""
    return parse_verdict(text, _TRUTHY)


def _parse_keyword_list(text: str) -> list[str]:
    """Best-effort extract the ``{"keywords": [...]}`` list (or a bare JSON
    list) from LLM text. Returns [] when nothing usable is found."""
    if not text:
        return []
    candidates = [text]
    for open_, close in (("{", "}"), ("[", "]")):
        start, end = text.find(open_), text.rfind(close)
        if 0 <= start < end:
            candidates.append(text[start:end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            obj = obj.get("keywords")
        if isinstance(obj, list):
            return [str(x).strip() for x in obj if isinstance(x, str) and x.strip()]
    return []


class LinkedInApplyState(BaseModel):
    keywords: str = ""              # search keyword(s); "A, B、C" = several search terms
    expand_keywords: bool = False   # let the LLM add a few closely related search terms
    location: str = "Taiwan"       # location text, e.g. "Taipei" / "United Kingdom" (blank /
                                   # "worldwide" can't be searched: warns, live run refuses)
    remote: bool = False           # only search remote jobs (LinkedIn f_WT=2)
    job_types: str = ""            # e.g. "part-time, contract" — checked per posting; "" = any
    include_external: bool = False  # also list external-apply jobs (external[] / ats_boards)
    external_only: bool = False     # only list external-apply jobs; never open Easy Apply
    phone: str = ""                # phone for the Easy Apply contact question
    nationality: str = "Taiwanese"  # default answer to nationality/citizenship questions
    years_experience: int = 3      # default answer to "years of experience" questions
    languages: str = ""            # spoken languages, e.g. "English, Chinese"; blank = such questions stay unanswered
    current_location: str = ""     # where the candidate lives, e.g. "Taipei, Taiwan"; blank = the home country
    authorized_countries: str = ""  # countries the candidate may work in besides the home country
    task_filter: str = ""          # optional 2nd gate: LLM relevance filter (nat-lang)
    tailor_resume: bool | None = None  # upload a résumé rewritten for each job; None = the admin switch
    resume_path: str = ""          # résumé file / folder to tailor from (default ATS_RESUME_PATH)
    tailor_job_type: ClassVar[str] = "linkedin_apply"
    max_applications: int = 5
    max_pages: int = 10
    dry_run: bool = True           # safety: don't click final Submit unless explicitly false
    run_id: int = 0
    usage: dict = {}
    llm_provider: str = ""
    llm_model: str = ""
    previous_error: str = ""


class LinkedInApplyFlow(FlowMixin, Flow[LinkedInApplyState]):

    @start()
    def validate_payload(self):
        self._check_required("keywords")
        if not split_keywords(self.state.keywords):
            # e.g. " , ; " — non-empty, but no search term survives the split.
            # Never fall through to an unrestricted search (or let expansion
            # invent terms for an empty request).
            raise ValueError(f"No search terms in keywords {self.state.keywords!r}")
        append_log(
            self.state.run_id,
            f"Payload validated — keywords '{self.state.keywords}', "
            f"location '{self.state.location or 'any'}', "
            f"max {self.state.max_applications} application(s), "
            f"dry_run={self.state.dry_run}",
        )
        return self.state.model_dump()

    @listen(validate_payload)
    def execute_apply(self, _):
        meter = UsageMeter()

        # The LLM (whichever provider/model the run selected) powers two optional
        # steps: keyword expansion and the relevance gate. It's resolved lazily,
        # so a run with neither makes no LLM call at all.
        llm_box: dict = {}

        def _get_llm():
            if "llm" not in llm_box:
                llm = None
                try:
                    from src.automation.harness.provider import resolve as resolve_llm
                    llm, _p, _m = resolve_llm(
                        self.state.llm_provider or None,
                        self.state.llm_model or None,
                        temperature=0.2,
                    )
                except Exception as exc:  # noqa: BLE001
                    llm_box["error"] = exc
                    append_log(self.state.run_id, f"No LLM available ({exc}).")
                llm_box["llm"] = meter.track(llm)
            return llm_box["llm"]

        # ── Search terms: the user's own (split on , 、 ; newline) + optional LLM expansion ──
        terms = split_keywords(self.state.keywords)
        if self.state.expand_keywords:
            terms = self._expand_terms(terms, _get_llm(), meter.add)
        append_log(self.state.run_id,
                   f"Search terms ({len(terms)}): " + ", ".join(f"'{t}'" for t in terms))

        # ── Relevance gate (optional second filter before applying) ──
        task_filter = (self.state.task_filter or "").strip()
        relevance_fn = None
        if task_filter:
            llm = _get_llm()
            if llm is None:
                raise NoJudge(llm_box.get("error"))
            append_log(self.state.run_id,
                       "Second gate active: filtering jobs by task_filter before applying.")

            def ask_judge(title: str, meta: str) -> str:
                result = kickoff_crew(LinkedInRelevanceCrew(llm=llm).crew(), {
                    "task_filter": task_filter,
                    "job_title": title,
                    "job_meta": meta,
                })
                meter.add(result)
                return (result.raw if hasattr(result, "raw") else str(result)) or ""

            relevance_fn = RelevanceGate(
                ask_judge, _parse_verdict, lambda m: append_log(self.state.run_id, m))

        resumes = None if self.state.external_only else job_resumes(self.state, _get_llm, meter)
        append_log(self.state.run_id, "Loading LinkedIn session and scanning jobs...")
        result = run_linkedin_apply(
            keywords=terms,
            location=self.state.location,
            remote=self.state.remote,
            job_types=self.state.job_types,
            phone=self.state.phone,
            nationality=self.state.nationality,
            years_experience=self.state.years_experience,
            languages=self.state.languages,
            current_location=self.state.current_location,
            authorized_countries=self.state.authorized_countries,
            max_applications=self.state.max_applications,
            max_pages=self.state.max_pages,
            dry_run=self.state.dry_run,
            include_external=self.state.include_external,
            external_only=self.state.external_only,
            relevance_fn=relevance_fn,
            **({"resumes": resumes} if resumes else {}),
            log=lambda m: append_log(self.state.run_id, m),
        )

        if result.get("external"):
            # After the LinkedIn browser is closed, and without asking LinkedIn anything.
            from src.jobapply.tools.apply_target import resolve_external
            resolve_external(result, log=lambda m: append_log(self.state.run_id, m))

        report_gate(result, relevance_fn)
        report_tailoring(result, resumes)
        self.state.usage = meter.total
        append_log(self.state.run_id, "LinkedIn apply run complete, formatting result...")
        return json.dumps(result, ensure_ascii=False)

    def _expand_terms(self, terms: list[str], llm, acc_usage) -> list[str]:
        """Ask the LLM for up to MAX_EXPANDED_TERMS related search terms and append
        the new ones. Fails open: any error keeps the user's terms unchanged."""
        run_id = self.state.run_id
        if llm is None:
            append_log(run_id, "expand_keywords is on but no LLM is available; "
                               "searching the given keyword(s) only.")
            return terms
        room = min(MAX_EXPANDED_TERMS, MAX_SEARCH_TERMS - len(terms))
        if room <= 0:
            return terms
        try:
            result = kickoff_crew(LinkedInKeywordCrew(llm=llm).crew(), {
                "keywords": ", ".join(terms),
                "location": self.state.location or "any",
                "task_filter": (self.state.task_filter or "").strip() or "(none)",
                "max_extra": room,
            })
            acc_usage(result)
            text = (result.raw if hasattr(result, "raw") else str(result)) or ""
        except Exception as exc:  # noqa: BLE001 — expansion must never fail the run
            append_log(run_id, f"Keyword expansion failed ({exc}); "
                               "searching the given keyword(s) only.")
            return terms
        known = {t.lower() for t in terms}
        extra = [t for t in split_keywords(_parse_keyword_list(text))
                 if t.lower() not in known][:room]
        if extra:
            append_log(run_id, "Keyword expansion added: " + ", ".join(f"'{t}'" for t in extra))
        else:
            append_log(run_id, f"Keyword expansion returned nothing usable ({text[:80]!r}).")
        return terms + extra
