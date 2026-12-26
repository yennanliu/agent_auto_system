"""Greenhouse answer planning — pure, unit-tested. Split out of ``greenhouse_apply_tool``.
"""
from collections.abc import Callable

from src.jobapply.tools.ats_common import (
    Question,
    answer_question,
    countries_in,  # noqa: F401 — re-exported for callers / tests
    decline_option,
    expand_keywords,  # noqa: F401 — re-exported for callers / tests
    job_countries,  # noqa: F401 — re-exported for callers / tests
    with_job_location,
)
from src.jobapply.tools.resume_tailor import tailored_text

# ── answer planning (pure; unit-tested) ──────────────────────────────────────

_STANDARD_TEXT = {"first_name": "first_name", "last_name": "last_name",
                  "email": "email", "phone": "phone"}


_KIND_BY_TYPE = {"input_text": "text", "textarea": "text", "input_file": "file",
                 "multi_value_single_select": "select",
                 "multi_value_multi_select": "multiselect"}


def plan_answers(job_data: dict, profile: dict,
                 answer_fn: Callable[[str, str, list[str]], str] | None = None,
                 ) -> tuple[list[dict], list[str]]:
    """Answer an application form described by the Job Board API.

    Returns ``(answers, unanswered)``: ``answers`` is
    ``[{field, kind, value, label}]`` with kind one of text / select /
    multiselect / file / location, and ``unanswered`` lists the labels of
    REQUIRED questions we could not answer — the caller skips such a job rather
    than submitting a guess. Optional questions without a confident answer are
    simply left blank. ``answer_fn(label, kind, options) -> str`` is consulted
    only for required custom questions the heuristics miss; return "" to abstain.
    """
    answers: list[dict] = []
    unanswered: list[str] = []
    paste_resume = False  # the form offers "Enter manually" beside the résumé upload
    profile = with_job_location(profile, (job_data.get("location") or {}).get("name"),
                                job_data.get("company_name"))

    def add(field: str, kind: str, value, label: str) -> None:
        answers.append({"field": field, "kind": kind, "value": value, "label": label})

    for q in job_data.get("questions") or []:
        label = (q.get("label") or "").strip()
        required = bool(q.get("required"))
        fields = [f for f in q.get("fields") or [] if f.get("type") in _KIND_BY_TYPE]
        names = {f.get("name") for f in fields}
        paste_resume = paste_resume or {"resume", "resume_text"} <= names
        done = False
        for f in fields:
            name, kind = f.get("name") or "", _KIND_BY_TYPE[f["type"]]
            options = [str(v.get("label")) for v in f.get("values") or [] if v.get("label")]
            if name in _STANDARD_TEXT:
                val = profile.get(_STANDARD_TEXT[name]) or ""
                if val:
                    add(name, "text", val, label)
                    done = True
                break
            if name == "resume":
                if profile.get("resume_path"):
                    add(name, "file", profile["resume_path"], label)
                    done = True
                break
            if name == "cover_letter":
                if profile.get("cover_letter_path"):
                    add(name, "file", profile["cover_letter_path"], label)
                    done = True
                break
            if name in ("resume_text", "cover_letter_text") and names & {"resume", "cover_letter"}:
                continue  # the paste-instead alternative of a file field
            # A custom question: the shared, platform-neutral rules.
            ans = answer_question(Question(name, label, kind, required, options), profile, answer_fn)
            if ans is not None:
                answers.append(ans)
                done = True
            break
        if required and not done and fields:
            unanswered.append(label or "(unlabelled question)")

    # Structured Education / Employment blocks (not in `questions`; the API
    # flags them as "education_required" / "employment_required"). Field ids
    # are fixed: school--0, degree--0, discipline--0, company-name-0, title-0…
    edu_mode, emp_mode = str(job_data.get("education") or ""), str(job_data.get("employment") or "")
    edu = profile.get("education") or {}
    if edu_mode.endswith(("_required", "_optional")):
        if edu.get("school") and edu.get("degree"):
            edu_opt = edu_mode.endswith("_optional")
            answers.append({"field": "school--0", "kind": "combo", "value": edu["school"],
                            "label": "School", "optional": edu_opt})
            answers.append({"field": "degree--0", "kind": "select", "value": edu["degree"],
                            "label": "Degree", "optional": edu_opt})
            if edu.get("discipline"):
                answers.append({"field": "discipline--0", "kind": "combo", "value": edu["discipline"],
                                "label": "Discipline", "optional": True})
            # Some boards add start / end date year inputs to the block (not in
            # the API; required on e.g. towerresearchcapital). "optional": filled
            # only where the form has them.
            for fld, key, lab in (("start-year--0", "start_year", "Start date year"),
                                  ("end-year--0", "end_year", "End date year")):
                if edu.get(key):
                    answers.append({"field": fld, "kind": "text", "value": edu[key],
                                    "label": lab, "optional": True})
        elif edu_mode.endswith("_required"):
            unanswered.append("Education (school / degree)")
    emp = profile.get("employment") or {}
    if emp_mode.endswith(("_required", "_optional")):
        if emp.get("company") and emp.get("title") and emp.get("start_month") and emp.get("start_year"):
            emp_opt = emp_mode.endswith("_optional")
            for fld, knd, val, lab in (("company-name-0", "text", emp["company"], "Company name"),
                                       ("title-0", "text", emp["title"], "Title"),
                                       ("start-date-month-0", "select", emp["start_month"], "Start date month"),
                                       ("start-date-year-0", "text", emp["start_year"], "Start date year"),
                                       ("current-role-0_1", "check", True, "Current role")):
                answers.append({"field": fld, "kind": knd, "value": val, "label": lab, "optional": emp_opt})
        elif emp_mode.endswith("_required"):
            unanswered.append("Employment (company / title / start date)")

    for q in job_data.get("location_questions") or []:
        for f in q.get("fields") or []:
            if f.get("name") == "location":
                if profile.get("location"):
                    add("location", "location", profile["location"], q.get("label") or "Location")
                elif q.get("required"):
                    unanswered.append(q.get("label") or "Location")

    # EEOC / compliance questions are voluntary; answer a required one with the
    # "decline to self-identify" option, never a guessed identity.
    for block in job_data.get("compliance") or []:
        for q in block.get("questions") or []:
            if not q.get("required"):
                continue
            label = q.get("label") or ""
            for f in q.get("fields") or []:
                options = [str(v.get("label")) for v in f.get("values") or [] if v.get("label")]
                pick = decline_option(options)
                if pick:
                    add(f.get("name") or "", "select", pick, label)
                else:
                    unanswered.append(label)
                break

    # Newer boards' self-identification survey: input id = the question id, and
    # the API flags the decline option explicitly. Same policy as EEOC above.
    demo = job_data.get("demographic_questions") or {}
    for q in (demo.get("questions") or []) if isinstance(demo, dict) else []:
        if not q.get("required"):
            continue
        label = q.get("label") or "demographic question"
        opts = q.get("answer_options") or []
        pick = next((o.get("label") for o in opts if o.get("decline_to_answer")), None) \
            or decline_option([o.get("label") or "" for o in opts])
        if pick and q.get("id"):
            kind = "multiselect" if q.get("type") == "multi_value_multi_select" else "select"
            add(str(q["id"]), kind, [pick] if kind == "multiselect" else pick, label)
        else:
            unanswered.append(f"{label} (demographic)")

    # tailor_resume: paste a JD-tailored résumé where the form offers "Enter
    # manually" — only for a job we will apply to, so a skipped one costs no
    # LLM call. Any failure keeps the planned file upload.
    if paste_resume and not unanswered:
        for i, a in enumerate(answers):
            if a["field"] == "resume" and a["kind"] == "file":
                text = tailored_text(profile, job_data)
                if text:
                    answers[i] = {"field": "resume_text", "kind": "paste", "value": text,
                                  "label": a["label"], "fallback": a}
                break

    return answers, unanswered
