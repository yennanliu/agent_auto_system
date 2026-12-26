"""Seek job details over GraphQL (no login, no browser) and answer planning: Seek's guard
rules on top of the shared planner.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable

from src.jobapply.tools.ats_common import (
    Question,
    answer_question,
    countries_in,
    match_option,
    parse_amount,
    rule_answer,
)
from src.jobapply.tools.ats_router import detect_ats
from src.jobapply.tools.ats_sources import _APPLY_SIGNAL, _links

# ── job details over GraphQL (no login, no browser) ──────────────────────────

_JOB_DETAILS_QUERY = (
    "query($jobId: ID!) { jobDetails(id: $jobId) { job { id title isExpired isLinkOut status "
    "advertiser { name } location { label } content(platform: WEB) "
    "products { questionnaire { questions } } } } }"
)


def fetch_job_details(client, base: str, job_id: str) -> dict | None:
    """The job's details from Seek's GraphQL (a GET: read-only), parsed by
    ``parse_job_details``. None when Seek doesn't know the job. Raises on an
    HTTP error (the caller turns that into a warning)."""
    resp = client.get(f"{base}/graphql", params={
        "query": _JOB_DETAILS_QUERY, "variables": json.dumps({"jobId": str(job_id)})})
    resp.raise_for_status()
    return parse_job_details(resp.json())


def parse_job_details(data: dict) -> dict | None:
    """GraphQL ``jobDetails`` response → ``{job_id, title, company, location,
    expired, link_out, questions, content}``; None for an unknown job."""
    job = (((data or {}).get("data") or {}).get("jobDetails") or {}).get("job")
    if not isinstance(job, dict) or not job.get("id"):
        return None
    products = job.get("products") or {}
    questionnaire = products.get("questionnaire") or {}
    questions = [q.strip() for q in questionnaire.get("questions") or [] if isinstance(q, str) and q.strip()]
    status = str(job.get("status") or "")
    return {
        "job_id": str(job["id"]),
        "title": (job.get("title") or "").strip(),
        "company": ((job.get("advertiser") or {}).get("name") or "").strip(),
        "location": ((job.get("location") or {}).get("label") or "").strip(),
        "expired": bool(job.get("isExpired")) or (bool(status) and status.lower() != "active"),
        "link_out": bool(job.get("isLinkOut")),
        "questions": questions,
        "content": job.get("content") or "",
    }


def offsite_ats_url(content_html: str) -> str:
    """An ATS *job* link the ad itself presents as how to apply ("Apply via
    https://jobs.lever.co/acme/<uuid>"), or "". A bare board link is not
    enough: it names every opening at the company, not this one."""
    for link in _links(content_html or "", need=_APPLY_SIGNAL):
        ref = detect_ats(link)
        if ref is not None and ref.supported and ref.job_id:
            return link
    return ""


# ── answer planning: Seek's guard rules + the shared planner ─────────────────

_RIGHT_TO_WORK = re.compile(r"right to work|work(ing)? rights|visa status|work visa|"
                            r"(eligible|eligibility|authori[sz]ed|entitled) to work", re.I)


_SPONSOR_OPT = re.compile(r"sponsor|require (a )?(work )?visa|need (a )?(work )?visa", re.I)


_NOTICE_Q = re.compile(r"\bnotice\b|how soon|when can you start|available to start", re.I)


_SALARY_Q = re.compile(r"salary|remuneration|compensation|pay expectation|expected (base )?pay", re.I)


_YES_NO = {"yes", "no"}


def _extra_answer(label: str, profile: dict) -> str | None:
    """The user's own "keyword: answer" line for this label, if any."""
    lbl = label.lower()
    return next((v for kw, v in profile.get("extra_answers") or [] if kw.lower() in lbl), None)


def _authorized_country(label: str, profile: dict, site_country: str) -> bool | None:
    """Is the candidate authorized to work in the country the question (or the
    market) is about? None when no authorized_countries list was given."""
    allowed = profile.get("authorized_countries") or set()
    if not allowed:
        return None
    named = countries_in(label) or countries_in(site_country)
    return bool(named) and named <= allowed


def _amount_k(text: str) -> float | None:
    """"$80k" → 80000, "$120,000" → 120000, "100000 AUD / year" → 100000."""
    m = re.search(r"(\d[\d,.\s]*)\s*(k)?\b", text or "", re.I)
    if not m:
        return None
    num = parse_amount(m.group(1).strip())
    if num is None:
        return None
    value = float(num)
    return value * 1000 if m.group(2) else value


def salary_option(options: list[str], salary: str) -> str | None:
    """The salary-band option nearest the expected salary ("$90k" for 92000).
    None unless the expectation parses and the options are amounts."""
    want = _amount_k(salary)
    if not want:
        return None
    priced = [(abs(v - want), o) for o in options if (v := _amount_k(o))]
    return min(priced)[1] if priced else None


def seek_rule(q: Question, profile: dict, site_country: str):
    """Seek-specific rules, consulted BEFORE the shared planner. Returns an
    answer value, ``"__skip__"`` (leave unanswered — the job is skipped if the
    question is required) or None (no Seek rule: use the shared planner)."""
    label, options = q.label, q.options
    statements = q.kind in ("select", "multiselect") and options \
        and not {o.strip().lower() for o in options} <= _YES_NO
    if _RIGHT_TO_WORK.search(label) and statements:
        # "Which statement best describes your right to work in Australia?"
        # Seek lists citizen / PR / visa kinds / sponsorship. The shared
        # planner would read an inferred "No" into "…visa with NO restrictions",
        # so this question is ONLY answered from the user's own extra answer
        # or, when they are not authorized there, the sponsorship statement.
        own = _extra_answer(label, profile)
        if own:
            return match_option(options, own) or "__skip__"
        if _authorized_country(label, profile, site_country) is False:
            return next((o for o in options if _SPONSOR_OPT.search(o)), None) or "__skip__"
        return "__skip__"  # citizen vs PR vs which visa: not ours to guess
    if _NOTICE_Q.search(label) and profile.get("notice_period") and not _extra_answer(label, profile):
        if q.kind == "text":
            return profile["notice_period"]
        hit = match_option(options, profile["notice_period"])
        if hit:
            return hit
    if _SALARY_Q.search(label) and q.kind in ("select", "multiselect") and profile.get("salary") \
            and not _extra_answer(label, profile):
        hit = salary_option(options, profile["salary"])
        if hit:
            return hit
    return None


def plan_seek_questions(questions: list[Question], profile: dict, site_country: str,
                        answer_fn: Callable[[str, str, list[str]], str] | None = None,
                        ) -> tuple[list[dict], list[str]]:
    """Like ``ats_common.plan_questions``, with ``seek_rule`` first. Returns
    ``(answers, unanswered required labels)`` — skip the job when the second
    list is not empty."""
    answers: list[dict] = []
    unanswered: list[str] = []
    for q in questions:
        rule = seek_rule(q, profile, site_country)
        if rule == "__skip__":
            a = None
        elif rule is not None:
            value = [rule] if q.kind == "multiselect" and not isinstance(rule, list) else rule
            a = {"field": q.key, "kind": q.kind, "value": value, "label": q.label}
        else:
            a = answer_question(q, profile, answer_fn)
        if a is not None:
            answers.append(a)
        elif q.required:
            unanswered.append(q.label or "(unlabelled question)")
    return answers, unanswered


def prescreen(labels: list[str], profile: dict) -> list[str]:
    """Questionnaire labels (from GraphQL, before any browser) that the shared
    rules refuse to guess — e.g. work authorization for a job in a country
    that can't be determined. Such a job is skipped without opening it."""
    return [lbl for lbl in labels if rule_answer(lbl, profile) == "__skip__"]
