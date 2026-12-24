"""
Which required questions cost the most applications?

``ats_apply`` / ``greenhouse_apply`` / ``seek_apply`` skip a job rather than
guess a required answer, and record the questions in the job's ``unanswered``.
``rank`` adds those up across runs. Answers saved to the default-answers file
(``ats_common.DEFAULT_ANSWERS_PATH``) are used by every later run.

Nothing here answers a question: the person does.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from src.automation.tools.ats_common import parse_extra_answers

# A saved answer applies to every question CONTAINING its keyword, so a short
# label ("Address?", "Degree") would also answer "Email address?" or "first-degree
# relatives". Those are reported but can't be saved this way.
MIN_KEYWORD_WORDS = 4
_DONE = ("submitted", "prepared")


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def keyword_for(question: str) -> str:
    """The part of a question to save as its ``keyword: answer`` keyword — no
    colon or line break, which that format can't hold — or "" when too short to
    mean only this question."""
    best = max(re.split(r"[:\n\r]", question or ""), key=len).strip().lstrip("#").strip()
    return best if len(_key(best).split()) >= MIN_KEYWORD_WORDS else ""


def rank(results: Iterable[dict], saved: Iterable[tuple[str, str]] = ()) -> list[dict]:
    """Unanswered questions over run results (oldest first), most useful first.

    ``unlocks`` counts the jobs where this is the only question still missing;
    ``jobs`` every job that asked it. Each job counts once, as its latest run
    left it, and not at all once applied to. Questions ``saved`` answers cover
    are left out."""
    latest: dict[tuple, tuple[str, list[str]]] = {}
    done: set[tuple] = set()

    def visit(result) -> None:
        if not isinstance(result, dict):
            return
        for step in result.get("steps") or []:
            visit(step.get("result") if isinstance(step, dict) else None)
        for job in (result.get("applied") or []) + (result.get("skipped") or []):
            if not isinstance(job, dict) or not job.get("job_id"):
                continue
            key = (job.get("platform") or "", str(job.get("token") or job.get("company") or "").lower(),
                   str(job["job_id"]))
            if job.get("status") in _DONE:
                done.add(key)
            elif job.get("unanswered"):
                latest[key] = (job.get("company") or "", [str(q) for q in job["unanswered"]])

    for result in results:
        visit(result)
    keywords = [kw.lower() for kw, _ in saved]
    out: dict[str, dict] = {}
    for key, (company, questions) in latest.items():
        if key in done:
            continue
        missing = {_key(q): q for q in questions
                   if _key(q) and not any(kw in q.lower() for kw in keywords)}
        for k, q in missing.items():
            row = out.setdefault(k, {"question": " ".join(q.split()), "keyword": keyword_for(q),
                                     "jobs": 0, "unlocks": 0, "companies": []})
            row["jobs"] += 1
            row["unlocks"] += len(missing) == 1
            if company and company not in row["companies"]:
                row["companies"].append(company)
    return sorted(out.values(), key=lambda r: (-r["unlocks"], -r["jobs"], r["question"]))


def template(rows: list[dict]) -> str:
    """A form to fill in: one ``keyword:`` line per question that can be saved."""
    lines = ["# Fill in the answers you want, exactly as the form's option is worded, then run:",
             "#   uv run python scripts/unanswered_questions.py save",
             "# Lines left blank are ignored.", ""]
    for row in rows:
        if row["keyword"]:
            lines += [f"# {row['jobs']} job(s), {row['unlocks']} missing only this — "
                      f"{', '.join(row['companies'][:4])}", f"{row['keyword']}: ", ""]
    return "\n".join(lines)


def new_answers(filled: str, existing: str) -> list[tuple[str, str]]:
    """The filled-in answers whose keyword isn't saved yet (never replaces one)."""
    def pairs(text: str) -> list[tuple[str, str]]:
        return parse_extra_answers("\n".join(ln for ln in text.splitlines()
                                             if not ln.lstrip().startswith("#")))
    known = {kw.lower() for kw, _ in pairs(existing)}
    return [(kw, ans) for kw, ans in dict(pairs(filled)).items() if kw.lower() not in known]
