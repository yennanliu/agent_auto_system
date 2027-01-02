import json
from types import SimpleNamespace
from typing import ClassVar

from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

from src.automation.flows.base import FlowMixin
from src.automation.flows.utils import UsageMeter, kickoff_crew, parse_json_obj, parse_verdict
from src.automation.progress import append_log
from src.jobapply.core.gate import NoJudge, RelevanceGate, report_gate
from src.jobapply.crews.tw104_area_crew.crew import TW104AreaCrew
from src.jobapply.crews.tw104_relevance_crew.crew import TW104RelevanceCrew
from src.jobapply.flows.greenhouse_apply_flow import (
    attach_llm_answers,
    build_llm_callbacks,
    job_resumes,
    report_tailoring,
)
from src.jobapply.tools.tw104_apply_tool import run_tw104_apply
from src.jobapply.tools.tw104_area import CANONICAL_NAMES, resolve_area

_TRUTHY = ("true", "yes", "y", "1", "相關", "符合", "是", "對")


def _parse_verdict(text: str) -> dict | None:
    """{"relevant": bool, "reason": str} from LLM text; None → caller fails open."""
    return parse_verdict(text, _TRUTHY)


def _parse_areas(text: str) -> list[str]:
    """Extract the ``areas`` list from a TW104AreaCrew JSON reply. Tolerates
    ```json fences / prose; returns [] if none found (caller then leaves the
    input unresolved)."""
    obj = parse_json_obj(text, "areas")
    if obj is None or not isinstance(obj["areas"], list):
        return []
    return [str(a) for a in obj["areas"] if a]


def _company_question_answerer(state) -> tuple:
    """(answer_fn or None, its token usage). The same grounded answerer the ATS
    flows use, fed this run's facts; the 104 flow keeps its own relevance gate,
    so that part of the shared builder is switched off."""
    if not ((state.candidate_background or "").strip() or state.answer_from_resume):
        return None, {}
    facts = SimpleNamespace(**{
        **state.model_dump(), "work_authorized": True, "needs_sponsorship": False,
        "authorized_countries": "Taiwan", "citizen_countries": "Taiwan", "tailor_resume": False})
    facts.task_filter = ""
    _relevance, answer_fn, _tailor, usage = build_llm_callbacks(facts)
    return answer_fn, usage


class TW104ApplyState(BaseModel):
    keyword: str = ""               # 104 search keyword (required)
    area: str = ""                  # optional 104 area code(s), e.g. 6001001000
    order: str = "1"                # listing sort order
    cover_letter: str = ""          # optional saved 推薦信 name; blank = site default
    task_filter: str = ""           # optional 2nd gate: LLM relevance filter (nat-lang)
    remote: bool = False            # only search 完全遠端 jobs (104 remoteWork=1)
    part_time: bool = False         # only search 兼職 jobs (104 工作性質 ro=2)
    max_applications: int = 5
    max_pages: int = 10
    dry_run: bool = True            # safety: don't click 確認送出 unless explicitly false
    # 公司提問 the saved answers miss: answered from the candidate's own facts by
    # the grounded screening answerer (it declines rather than invent). Off unless
    # a background or answer_from_resume is given; such jobs are then skipped.
    candidate_background: str = ""
    answer_from_resume: bool = False
    resume_path: str = ""
    # Add the most relevant bullets of a résumé rewritten for the job to the letter
    # (104's form takes no résumé file). None = the admin switch.
    tailor_resume: bool | None = None
    tailor_job_type: ClassVar[str] = "tw104_apply"
    extra_answers: str = ""
    first_name: str = ""
    last_name: str = ""
    current_location: str = ""
    years_experience: int = 0
    salary_expectation: str = ""
    llm_answer_scope: str = "all"   # all | select (choice questions only)
    llm_sensitive: str = "answer"   # answer | skip
    run_id: int = 0
    usage: dict = {}
    llm_provider: str = ""
    llm_model: str = ""
    previous_error: str = ""


class TW104ApplyFlow(FlowMixin, Flow[TW104ApplyState]):

    @start()
    def validate_payload(self):
        self._check_required("keyword")
        append_log(
            self.state.run_id,
            f"Payload validated — keyword '{self.state.keyword}', "
            f"area '{self.state.area or 'all'}', "
            f"max {self.state.max_applications} application(s), "
            f"dry_run={self.state.dry_run}",
        )
        return self.state.model_dump()

    @listen(validate_payload)
    def execute_apply(self, _):
        meter = UsageMeter()

        # The LLM (whichever provider/model the run selected) powers two optional
        # steps: enriching a free-form area into 104 codes, and the relevance
        # gate. It's resolved lazily and shared, so a run with neither need makes
        # no LLM call at all.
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

        # ── Area: name/typo/English → 104 code(s). Static table first; the LLM
        # only runs for tokens the table misses (rare), so common inputs are free.
        def _area_llm_fn(unresolved: str) -> str:
            llm = _get_llm()
            if llm is None:
                return ""
            result = kickoff_crew(TW104AreaCrew(llm=llm).crew(), {
                "raw_input": unresolved,
                "valid_areas": ", ".join(CANONICAL_NAMES),
            })
            meter.add(result)
            text = (result.raw if hasattr(result, "raw") else str(result)) or ""
            names = _parse_areas(text)
            return ", ".join(names)

        area_codes, _note = resolve_area(
            self.state.area, llm_fn=_area_llm_fn,
            log=lambda m: append_log(self.state.run_id, m),
        )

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
                result = kickoff_crew(TW104RelevanceCrew(llm=llm).crew(), {
                    "task_filter": task_filter,
                    "job_title": title,
                    "job_meta": meta,
                })
                meter.add(result)
                return (result.raw if hasattr(result, "raw") else str(result)) or ""

            relevance_fn = RelevanceGate(
                ask_judge, _parse_verdict, lambda m: append_log(self.state.run_id, m))

        answer_fn, answer_usage = _company_question_answerer(self.state)

        resumes = job_resumes(self.state, _get_llm, meter)

        append_log(self.state.run_id, "Loading 104.com.tw session and scanning jobs...")
        result = run_tw104_apply(
            keyword=self.state.keyword,
            area=area_codes,
            order=self.state.order or "1",
            max_applications=self.state.max_applications,
            max_pages=self.state.max_pages,
            cover_letter=self.state.cover_letter,
            remote=self.state.remote,
            part_time=self.state.part_time,
            dry_run=self.state.dry_run,
            relevance_fn=relevance_fn,
            log=lambda m: append_log(self.state.run_id, m),
            answer_fn=answer_fn,
            **({"resumes": resumes} if resumes else {}),
        )
        attach_llm_answers(result, answer_fn)
        for key in meter.total:
            meter.total[key] += answer_usage.get(key, 0)

        report_gate(result, relevance_fn)
        report_tailoring(result, resumes)
        self.state.usage = meter.total
        append_log(self.state.run_id, "104 apply run complete, formatting result...")
        return json.dumps(result, ensure_ascii=False)
