#!/usr/bin/env python3
"""Re-run greenhouse_apply for a country in small batches that stop themselves when
Greenhouse starts answering every Submit with an e-mailed security code.

After many applications from one e-mail / IP in a short time, Greenhouse stops
confirming submissions and asks for an e-mailed security code instead. The run
records each of those jobs as "pending" in the ledger (data/greenhouse_applied.json),
so later runs never retry them, and every further Submit is wasted on the same wall.
This script handles both problems:

  release  find the security-code outcomes in recent greenhouse_apply runs and drop
           their "pending" ledger entries so the jobs can be applied to again
           (lists only; pass --apply to change the ledger)
  run      create + trigger greenhouse_apply jobs for one country, cloned from an
           earlier job (your profile, résumé and answers), in batches of
           --batch-size applications; watch each run and cancel it after
           --max-verify-streak security codes in a row (the throttle has kicked in)
  retry    release --apply, then run

Talks to the running server's API (AUTO_API_URL, default http://localhost:8000; log in
with AUTO_API_USER / AUTO_API_PASSWORD, default admin / admin). The board list comes
from the scan cache of scripts/greenhouse_country_boards.py. Run it from the checkout
whose data/ holds the ledger and the cache.

Usage:
    uv run python scripts/greenhouse_retry.py release --since 2026-12-04
    uv run python scripts/greenhouse_retry.py release --since 2026-12-04 --apply
    uv run python scripts/greenhouse_retry.py run uk --batches 3 --batch-size 20
    uv run python scripts/greenhouse_retry.py retry uk germany --since 2026-12-04
    # cron, once a day at 10:00:
    # 0 10 * * * cd /path/to/agent_auto_system && uv run python scripts/greenhouse_retry.py retry uk germany --since 2026-12-04 >> data/greenhouse_retry.log 2>&1
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import greenhouse_country_boards as boards_mod  # noqa: E402

from src.jobapply.tools.ats_common import _locked, _write_ledger, load_ledger  # noqa: E402

JOB_TYPE = "greenhouse_apply"
TERMINAL = {"success", "failed", "cancelled"}
_SCAN = re.compile(r"scan #\d+\] (?P<token>[\w.-]+)/(?P<job_id>\d+) ")
_VERIFY = re.compile(r"⚠ (?P<job_id>\d+): e-mail security code required")
_CONFIRMED = re.compile(r"✓ (?P<token>[\w.-]+)/(?P<job_id>\d+): submitted AND confirmed")


# ── log parsing (pure) ───────────────────────────────────────────────────────
def log_messages(log) -> list[str]:
    """A run's log (JSON list of {ts, msg}, or the raw string) as plain messages."""
    if isinstance(log, str):
        try:
            log = json.loads(log)
        except ValueError:
            return log.splitlines()
    return [e.get("msg", "") if isinstance(e, dict) else str(e) for e in (log or [])]


def outcomes(messages: list[str]) -> list[tuple[str, str]]:
    """[(kind, "token/job_id")] in log order; kind is "confirmed" or "verify".
    The security-code line names only the job id, so it is paired with the last
    scanned job carrying that id."""
    out, last = [], {}
    for m in messages:
        if s := _SCAN.search(m):
            last[s["job_id"]] = s["token"]
        elif v := _VERIFY.search(m):
            token = last.get(v["job_id"])
            if token:
                out.append(("verify", f"{token}/{v['job_id']}"))
        elif c := _CONFIRMED.search(m):
            out.append(("confirmed", f"{c['token']}/{c['job_id']}"))
    return out


def verify_streak(events: list[tuple[str, str]]) -> int:
    """Security codes in a row at the end of the run so far."""
    n = 0
    for kind, _ in reversed(events):
        if kind != "verify":
            break
        n += 1
    return n


def _utc(value) -> datetime.datetime | None:
    """An ISO time as aware UTC (the API's are naive UTC, the ledger's carry an offset)."""
    try:
        at = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=datetime.UTC)


def releasable(ledger: dict, verified: dict[str, datetime.datetime], confirmed: set[str]) -> list[str]:
    """Ledger keys safe to drop: hit the security-code wall, never confirmed anywhere,
    and still only "pending" (an "applied" entry is never touched). ``verified`` maps a
    key to the end of the last run that hit the wall on it: an entry written after that
    is a later Submit the employer may have received, so it stays."""
    keep = []
    for key in sorted(verified.keys() - confirmed):
        entry = ledger.get(key)
        if not isinstance(entry, dict) or entry.get("status") != "pending":
            continue
        submitted_at = _utc(entry.get("applied_at"))
        if submitted_at and submitted_at <= verified[key]:
            keep.append(key)
    return keep


# ── API ──────────────────────────────────────────────────────────────────────
def client() -> httpx.Client:
    c = httpx.Client(base_url=os.getenv("AUTO_API_URL", "http://localhost:8000"), timeout=60)
    r = c.post("/api/auth/login", json={"username": os.getenv("AUTO_API_USER", "admin"),
                                        "password": os.getenv("AUTO_API_PASSWORD", "admin")})
    if r.status_code != 200:
        sys.exit(f"login failed ({r.status_code}): set AUTO_API_USER / AUTO_API_PASSWORD")
    return c


def recent_runs(c: httpx.Client, since: str) -> list[dict]:
    runs, offset = [], 0
    while True:
        page = c.get("/api/runs", params={"job_type": JOB_TYPE, "started_after": since,
                                          "limit": 100, "offset": offset}).json()
        if not page:
            return runs
        runs += page
        offset += len(page)


def run_detail(c: httpx.Client, run_id: int) -> dict:
    return c.get(f"/api/runs/{run_id}").json()


# ── release ──────────────────────────────────────────────────────────────────
def release(args, c: httpx.Client | None = None) -> None:
    c = c or client()
    verified, confirmed = {}, set()
    for run in recent_runs(c, args.since):
        detail = run if "log" in run else run_detail(c, run["id"])
        finished = _utc(detail.get("finished_at"))
        for kind, key in outcomes(log_messages(detail.get("log"))):
            if kind == "confirmed":
                confirmed.add(key)
            elif finished:  # a run still going is left for the next release
                verified[key] = max(finished, verified.get(key, finished))
    path = args.ledger
    with _locked(path):
        ledger = load_ledger(path)
        keys = releasable(ledger, verified, confirmed)
        print(f"{len(verified)} security-code outcome(s) since {args.since}; "
              f"{len(keys)} still 'pending' in {path}")
        for k in keys:
            print(f"  {k}  {ledger[k].get('company', '')} | {ledger[k].get('title', '')}")
        if args.apply and keys:
            for k in keys:
                del ledger[k]
            _write_ledger(path, ledger)
            print(f"released {len(keys)} job(s)")
        elif keys:
            print("dry run - pass --apply to release them")


# ── run ──────────────────────────────────────────────────────────────────────
def _payload(job: dict) -> dict:
    p = job.get("payload") or {}
    return json.loads(p) if isinstance(p, str) else p  # stored as a JSON string


def template_payload(c: httpx.Client, job_id: int | None) -> dict:
    if job_id:
        return _payload(c.get(f"/api/jobs/{job_id}").json())
    for job in c.get("/api/jobs").json():  # newest first
        p = _payload(job)
        if job["job_type"] == JOB_TYPE and p.get("dry_run") is False and p.get("resume_path"):
            print(f"template: job {job['id']} ({job['name']})")
            return p
    sys.exit("no earlier real greenhouse_apply job to copy - pass --template-job")


def country_boards(country_key: str, cache_path: str, skip: int, top: int | None) -> tuple[list[str], dict]:
    country = boards_mod.COUNTRIES.get(country_key)
    if not country:
        sys.exit(f"unknown country {country_key!r} - known: {', '.join(boards_mod.COUNTRIES)}")
    cache = boards_mod.load_cache(Path(cache_path))
    if not cache.get("boards"):
        sys.exit(f"no scan cache at {cache_path} - run greenhouse_country_boards.py scan")
    ranked = [b for b, _ in boards_mod.rank_boards(cache["boards"], country)]
    return ranked[skip: skip + top if top else None], country


def watch(c: httpx.Client, run_id: int, max_streak: int, poll: int) -> tuple[str, list]:
    """Wait for the run; cancel it once the security-code streak reaches max_streak."""
    cancelled = False
    while True:
        d = run_detail(c, run_id)
        events = outcomes(log_messages(d.get("log")))
        if d["status"] in TERMINAL:
            return ("throttled" if cancelled else d["status"]), events
        if not cancelled and max_streak and verify_streak(events) >= max_streak:
            print(f"  run {run_id}: {max_streak} security codes in a row - throttled, cancelling")
            c.post(f"/api/runs/{run_id}/cancel")
            cancelled = True
        time.sleep(poll)


def run(args, c: httpx.Client | None = None) -> None:
    c = c or client()
    base = template_payload(c, args.template_job)
    today = datetime.date.today().isoformat()
    for key in args.countries:
        boards, country = country_boards(key, args.cache, args.skip, args.top)
        print(f"{country['name']}: {len(boards)} boards, up to {args.batches} batch(es) "
              f"of {args.batch_size}")
        for batch in range(1, args.batches + 1):
            payload = dict(base, boards=", ".join(boards), location=country["location"],
                           max_applications=args.batch_size, max_per_board=args.max_per_board,
                           dry_run=args.dry_run)
            name = (f"Greenhouse retry: {country['name']} SWE/AI batch {batch} "
                    f"({len(boards)} boards, {today}{', dry run' if args.dry_run else ''})")
            job = c.post("/api/jobs", json={"name": name, "job_type": JOB_TYPE,
                                            "payload": payload}).json()
            run_id = c.post(f"/api/jobs/{job['id']}/run").json()["run_id"]
            print(f"  batch {batch}: job {job['id']} run {run_id}")
            status, events = watch(c, run_id, args.max_verify_streak, args.poll)
            ok = [k for kind, k in events if kind == "confirmed"]
            walls = sum(kind == "verify" for kind, _ in events)
            print(f"  batch {batch}: {status} - {len(ok)} confirmed, {walls} security code(s)")
            for k in ok:
                print(f"    ✓ {k}")
            if status == "throttled":
                print("  Greenhouse is throttling - stopping; release + retry later")
                return
            if not ok:
                print(f"  nothing left to apply to in {country['name']}")
                break
            if batch < args.batches:
                time.sleep(args.pause_minutes * 60)


def retry(args) -> None:
    c = client()
    args.apply = True
    release(args, c)
    run(args, c)


# ── CLI ──────────────────────────────────────────────────────────────────────
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def release_args(p):
        p.add_argument("--since", default=datetime.date.today().isoformat(),
                       help="look at runs started on/after this day (YYYY-MM-DD, default today)")
        p.add_argument("--ledger", default=os.getenv("GREENHOUSE_LEDGER",
                                                     "data/greenhouse_applied.json"))

    def run_args(p):
        p.add_argument("countries", nargs="+", help=f"any of: {', '.join(boards_mod.COUNTRIES)}")
        p.add_argument("--cache", default=boards_mod.DEFAULT_CACHE)
        p.add_argument("--template-job", type=int,
                       help="job to copy the profile from (default: newest real greenhouse_apply job)")
        p.add_argument("--top", type=int, help="only the N boards with most matching roles")
        p.add_argument("--skip", type=int, default=0, help="skip the first N ranked boards")
        p.add_argument("--batches", type=int, default=3)
        p.add_argument("--batch-size", type=int, default=20, help="max applications per run")
        p.add_argument("--max-per-board", type=int, default=8)
        p.add_argument("--max-verify-streak", type=int, default=3,
                       help="cancel a run after this many security codes in a row (0 = never)")
        p.add_argument("--pause-minutes", type=int, default=15, help="wait between batches")
        p.add_argument("--poll", type=int, default=20, help="seconds between status checks")
        p.add_argument("--dry-run", action="store_true", help="fill forms but never submit")

    p = sub.add_parser("release", help="free security-code jobs in the ledger")
    release_args(p)
    p.add_argument("--apply", action="store_true", help="actually edit the ledger")
    p.set_defaults(func=release)

    p = sub.add_parser("run", help="apply in self-stopping batches")
    run_args(p)
    p.set_defaults(func=run)

    p = sub.add_parser("retry", help="release --apply, then run")
    release_args(p)
    run_args(p)
    p.set_defaults(func=retry)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
