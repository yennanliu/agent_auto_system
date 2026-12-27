"""Evaluate ``tailor_resume`` on YOUR résumé(s) against real job postings —
read-only: fetches public Greenhouse job descriptions, never fills or submits
anything.

For each job it runs the same path an apply run does (library pick → keyword
plan → LLM rewrite → fact check → review → one retry) and reports, base →
tailored: ATS keyword coverage, share of bullets with a number, duplicate
bullets, JD focus, and the JD requirements left unclaimed. Tailored copies are
written to ``--out`` for reading.

    uv run python scripts/resume_tailor_eval.py --resume ~/Desktop/job_cv_new \\
        --first Yen-Nan --last Liu --email me@example.com \\
        --jobs deliveroo/8243077,riskledger/4929654101 [--provider gemini --model gemini/gemini-2.5-flash]

``--jobs`` takes ``token/job_id`` or Greenhouse job URLs. ``--cases DIR`` reads
the postings from ``DIR/*.json`` instead ({"id", "title", "company_name",
"content"} — the Greenhouse job shape), so CI evaluates checked-in fixtures
with no posting to go stale:

    uv run python scripts/resume_tailor_eval.py --resume tests/fixtures/resume_library \
        --cases tests/fixtures/resume_tailor/jobs --first Mei --last Lin \
        --email mei.lin@example.com --min-coverage 0.7 --allow-failures 1 --report report.md

A job fails when it fell back to the file, its tailored copy fails the fact
check, it writes a word the plan lists as unsupported, or it covers less than
``--min-coverage`` of the supported keywords. Exit 1 when more than
``--allow-failures`` jobs fail (default 0).
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from src.jobapply.flows import greenhouse_apply_flow as flow  # noqa: E402
from src.jobapply.tools import resume_tailor as rt  # noqa: E402
from src.jobapply.tools.resume_library import ResumeLibrary  # noqa: E402

_API = "https://boards-api.greenhouse.io/v1/boards"


def _job_ref(s: str) -> tuple[str, str]:
    m = re.search(r"(?:greenhouse\.io/(?:embed/job_app\?for=)?)?([\w-]+)/jobs/(\d+)", s)
    if m:
        return m.group(1), m.group(2)
    token, _, job_id = s.strip().partition("/")
    return token, job_id


def load_jobs(args, client) -> list[tuple[str, dict]]:
    """``[(ref, job)]`` from ``--cases`` files and / or live ``--jobs``; a
    closed posting comes back with an empty job."""
    jobs: list[tuple[str, dict]] = []
    if args.cases:
        for path in sorted(Path(args.cases).glob("*.json")):
            job = json.loads(path.read_text(encoding="utf-8"))
            job.setdefault("id", path.stem)
            jobs.append((f"case/{path.stem}", job))
    for ref in [r for r in (args.jobs or "").split(",") if r.strip()]:
        token, job_id = _job_ref(ref)
        resp = client.get(f"{_API}/{token}/jobs/{job_id}")
        job = resp.json() if resp.status_code == 200 else {}
        if job.get("content"):
            job.setdefault("company_name", token)
        jobs.append((f"{token}/{job_id}", job if job.get("content") else {}))
    return jobs


def verdict(text: str, base: str, supplement: str, identity: dict, jd: str,
            plan: "rt.KeywordPlan", min_coverage: float) -> str:
    """"" when the tailored copy passes, else the reason it fails."""
    if not text:
        return "fell back to the file"
    why = rt.accept(text, base, identity, jd, facts=supplement)[1]
    if why:
        return f"fact check: {why}"
    claimed = [k for k in plan.unsupported if rt._has_word(text, k)]
    if claimed:
        return "writes unsupported: " + ", ".join(claimed[:5])
    covered, missing = rt.keyword_coverage(text, plan)
    if plan.supported and len(covered) < min_coverage * len(plan.supported):
        return f"keywords {len(covered)}/{len(plan.supported)} (missing {', '.join(missing[:5])})"
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--resume", required=True, help="a résumé file or a folder of role variants")
    ap.add_argument("--jobs", default="", help="comma-separated token/job_id or job URLs")
    ap.add_argument("--cases", default="", help="a folder of job postings as JSON (offline JDs)")
    ap.add_argument("--min-coverage", type=float, default=0.0,
                    help="fail a job covering less than this share of its supported keywords")
    ap.add_argument("--allow-failures", type=int, default=0,
                    help="exit 0 with up to this many failed jobs (LLM variance)")
    ap.add_argument("--report", default="", help="also write the result table to this file")
    ap.add_argument("--first", required=True)
    ap.add_argument("--last", required=True)
    ap.add_argument("--email", required=True)
    ap.add_argument("--provider", default="gemini")
    ap.add_argument("--model", default="gemini/gemini-2.5-flash")
    ap.add_argument("--out", default="data/tailored_resumes/eval")
    args = ap.parse_args()
    if not (args.jobs or args.cases):
        ap.error("give --jobs and/or --cases")

    os.environ["TAILORED_RESUME_DIR"] = args.out
    logs: list[str] = []
    flow.append_log = lambda _rid, m: logs.append(m)
    state = flow.GreenhouseApplyState(tailor_resume=True, run_id=1, llm_provider=args.provider,
                                      llm_model=args.model, first_name=args.first,
                                      last_name=args.last, email=args.email)
    tailor = flow.build_llm_callbacks(state)[2]
    if tailor is None:
        print("no LLM available: " + "; ".join(logs))
        return 1
    library = ResumeLibrary.load(os.path.expanduser(args.resume))
    identity = {"first_name": args.first, "last_name": args.last, "email": args.email}
    failures = 0
    rows = []
    with httpx.Client(timeout=30) as client:
        jobs = load_jobs(args, client)
    for ref, job in jobs:
        if not job:
            print(f"\n== {ref}: posting closed — skipped")
            continue
        jd = rt.job_description(job)
        variant, _ = library.pick(job.get("title") or "", jd)
        base, supplement = variant.text, library.supplement(variant)
        plan = rt.keyword_plan(jd, f"{base}\n{supplement}", company=job.get("company_name") or "")
        logs.clear()
        text = tailor.rewrite(base, job, supplement=supplement)
        failed = verdict(text, base, supplement, identity, jd, plan, args.min_coverage)
        failures += bool(failed)
        cov = lambda t: len(rt.keyword_coverage(t, plan)[0])  # noqa: E731
        n = len(plan.supported) or 1
        rows.append((ref, (job.get("title") or "")[:44], variant.name,
                     f"{cov(base)}/{n} → {cov(text)}/{n}" if text else "file",
                     f"{rt.metric_share(base):.0%} → {rt.metric_share(text):.0%}" if text else "",
                     f"{len(rt.duplicate_bullets(base))} → {len(rt.duplicate_bullets(text))}"
                     if text else "",
                     "retry" if any("retrying once" in m for m in logs) else "",
                     ", ".join(plan.unsupported[:5]),
                     f"FAIL: {failed}" if failed else "ok"))
        print(f"\n== {ref} {job.get('title')}\n" + "\n".join(f"   {m}" for m in logs))
    ok = len(rows) - failures
    table = ("| job | title | variant | ATS keywords | bullets w/ number | duplicate bullets "
             "| retry | not claimed | result |\n|" + "---|" * 9 + "\n"
             + "\n".join("| " + " | ".join(r) + " |" for r in rows)
             + f"\n\n{ok}/{len(rows)} tailored and safe "
               f"(model {args.model}; up to {args.allow_failures} failure(s) allowed)")
    print("\n" + table + f"\ncopies in {args.out}")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text("## Résumé tailor eval\n\n" + table + "\n", encoding="utf-8")
    if not rows:
        print("no job could be evaluated")
        return 1
    return 1 if failures > args.allow_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
