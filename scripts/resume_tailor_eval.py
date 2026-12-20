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

``--jobs`` takes ``token/job_id`` or Greenhouse job URLs. Exit 1 if any job
fell back to the file or a tailored copy fails the fact check.
"""
import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from src.automation.flows import greenhouse_apply_flow as flow  # noqa: E402
from src.automation.tools import resume_tailor as rt  # noqa: E402
from src.automation.tools.resume_library import ResumeLibrary  # noqa: E402

_API = "https://boards-api.greenhouse.io/v1/boards"


def _job_ref(s: str) -> tuple[str, str]:
    m = re.search(r"(?:greenhouse\.io/(?:embed/job_app\?for=)?)?([\w-]+)/jobs/(\d+)", s)
    if m:
        return m.group(1), m.group(2)
    token, _, job_id = s.strip().partition("/")
    return token, job_id


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--resume", required=True, help="a résumé file or a folder of role variants")
    ap.add_argument("--jobs", required=True, help="comma-separated token/job_id or job URLs")
    ap.add_argument("--first", required=True)
    ap.add_argument("--last", required=True)
    ap.add_argument("--email", required=True)
    ap.add_argument("--provider", default="gemini")
    ap.add_argument("--model", default="gemini/gemini-2.5-flash")
    ap.add_argument("--out", default="data/tailored_resumes/eval")
    args = ap.parse_args()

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
        for ref in [r for r in args.jobs.split(",") if r.strip()]:
            token, job_id = _job_ref(ref)
            resp = client.get(f"{_API}/{token}/jobs/{job_id}")
            job = resp.json() if resp.status_code == 200 else {}
            if not job.get("content"):
                print(f"\n== {token}/{job_id}: posting closed (HTTP {resp.status_code}) — skipped")
                continue
            job.setdefault("company_name", token)
            jd = rt.job_description(job)
            variant, _ = library.pick(job.get("title") or "", jd)
            base, supplement = variant.text, library.supplement(variant)
            plan = rt.keyword_plan(jd, f"{base}\n{supplement}")
            logs.clear()
            text = tailor.rewrite(base, job, supplement=supplement)
            safe = bool(text) and rt.accept(text, base, identity, jd, facts=supplement)[1] == ""
            failures += not safe
            cov = lambda t: len(rt.keyword_coverage(t, plan)[0])  # noqa: E731
            n = len(plan.supported) or 1
            rows.append((f"{token}/{job_id}", (job.get("title") or "")[:44], variant.name,
                         f"{cov(base)}/{n} → {cov(text)}/{n}" if text else "file",
                         f"{rt.metric_share(base):.0%} → {rt.metric_share(text):.0%}" if text else "",
                         f"{len(rt.duplicate_bullets(base))} → {len(rt.duplicate_bullets(text))}"
                         if text else "",
                         "retry" if any("retrying once" in m for m in logs) else "",
                         ", ".join(plan.unsupported[:5])))
            print(f"\n== {token}/{job_id} {job.get('title')}\n" + "\n".join(f"   {m}" for m in logs))
    print("\n| job | title | variant | ATS keywords | bullets w/ number | duplicate bullets "
          "| retry | not claimed |\n|" + "---|" * 8)
    for r in rows:
        print("| " + " | ".join(r) + " |")
    print(f"\n{len(rows) - failures}/{len(rows)} tailored and safe; copies in {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
