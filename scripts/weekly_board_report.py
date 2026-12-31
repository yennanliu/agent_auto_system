#!/usr/bin/env python3
"""Weekly "new roles" board report: rescan Greenhouse + Workday, open one issue per list.

One command for the cron job (.github/workflows/weekly-board-report.yml, or a local
crontab). It runs the two scans, then renders the same lists as the manual reports

    greenhouse_country_boards.py report <country>     one issue per country preset
    ats_region_report.py asia|europe [--role ai]      Workday, per region and role

but keeps only the roles no earlier run has listed. What was listed is remembered in
`report/weekly_boards/seen.json` (posting ids only), which the workflow commits back.
A list with no new role opens no issue. No LLM is involved: titles and locations are
matched by the rules of the two report scripts.

    uv run python scripts/weekly_board_report.py                    # scan + write the markdown
    uv run python scripts/weekly_board_report.py --create-issue     # ... and open the issues
    uv run python scripts/weekly_board_report.py --skip-scan        # report from the caches as they are
    uv run python scripts/weekly_board_report.py --skip-scan --seed # remember today's roles, report nothing

`seen.json` is written only by `--create-issue` (list by list, right after its issue is
open, so a run that dies half way does not repeat the issues it made) and by `--seed`.
Without the file every open role is new, which is the first, full list.

Roles in the applied ledgers (`data/greenhouse_applied.json`, `data/ats_applied.json`)
are left out as well when those files exist, i.e. on the machine that applies; CI has
none. `--exclude-board` / `BOARD_REPORT_EXCLUDE` (comma separated) leaves employers out:
a Greenhouse board name or a Workday tenant.

Exit 1, with no issue and nothing remembered, when a scan fails or comes back empty.

Workday throttles a datacenter address hard (a GitHub runner checks about 250 boards an
hour), so the workflow splits the work over jobs, each on its own runner:

    --only greenhouse --create-issue                 the Greenhouse lists, on their own
    --only workday --scan-only --shard 2/6           one sixth of the Workday boards → a cache file
    --only workday --workday-shards DIR --create-issue   merge those files, then the Workday lists

A shard that never arrived is reported and left out: its roles are not remembered, so
next week's run lists them.
"""
import argparse
import datetime
import importlib.util
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gcb = _load("greenhouse_country_boards")
arr = _load("ats_region_report")

DEFAULT_SEEN = "report/weekly_boards/seen.json"
DEFAULT_OUT_DIR = "data/weekly_board_reports"
GREENHOUSE_LEDGER = "data/greenhouse_applied.json"
ATS_LEDGER = "data/ats_applied.json"
PLATFORMS = ("greenhouse", "workday")
SCAN_ATTEMPTS = 3            # the first pass + two `--resume` passes for unanswered boards
WORKDAY_LISTS = [(region, role) for role in arr.ROLES for region in arr.REGIONS]


# ── identity of a posting ────────────────────────────────────────────────────
def greenhouse_id(url: str) -> str:
    """The posting id (unique across boards); a URL without one is its own id."""
    m = re.search(r"gh_jid=(\d+)", url) or re.search(r"/jobs/(\d+)", url)
    return m.group(1) if m else url


def workday_id(url: str) -> str:
    """`<tenant>.<wdN>|<Title_REQ>`: the location segment of a Workday URL can change."""
    m = re.match(r"https?://([^/]+)/(?:.*/)?([^/?#]+)/?(?:[?#].*)?$", url)
    if not m:
        return url
    host = m.group(1).lower().removesuffix(".myworkdayjobs.com")
    return f"{host}|{m.group(2)}"


def ledger_ids(greenhouse_path: Path, ats_path: Path) -> tuple[set[str], set[str]]:
    """(greenhouse ids, workday ids) of postings already applied to (or submitted)."""
    gh, wd = set(), set()
    for key in _read_json(greenhouse_path):               # "<board>/<id>"
        gh.add(key.rsplit("/", 1)[-1])
    for key in _read_json(ats_path):                      # "<platform>:<board>/…/<posting>"
        platform, _, rest = key.partition(":")
        if platform == "greenhouse":
            gh.add(rest.rsplit("/", 1)[-1])
        elif platform == "workday" and "/" in rest:
            wd.add(f"{rest.split('/', 1)[0].lower()}|{rest.rsplit('/', 1)[-1]}")
    return gh, wd


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


# ── seen store ───────────────────────────────────────────────────────────────
def load_seen(path: Path) -> dict[str, set[str]]:
    raw = _read_json(path)
    return {"greenhouse": set(raw.get("greenhouse", [])), "workday": set(raw.get("workday", []))}


def save_seen(path: Path, seen: dict[str, set[str]], date: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": date, **{k: sorted(v) for k, v in seen.items()}},
                              indent=0) + "\n")
    tmp.replace(path)


# ── scans ────────────────────────────────────────────────────────────────────
def unanswered_greenhouse(cache: dict) -> int:
    return cache.get("candidates", 0) - len(set(cache.get("boards", {})) | set(cache.get("dead", [])))


def unanswered_workday(cache: dict) -> int:
    state = (cache.get("platforms") or {}).get("workday", {})
    return state.get("candidates", 0) - len(set(state.get("boards", {})) | set(state.get("dead", [])))


def run_scan(script: str, extra: list[str], cache: Path, unanswered) -> None:
    """Scan, then `--resume` while boards are left unanswered (a throttle is not a 404)."""
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    for attempt in range(SCAN_ATTEMPTS):
        cmd = [sys.executable, str(ROOT / "scripts" / script), "scan", *extra,
               "--cache", str(cache), *(["--resume"] if attempt else [])]
        subprocess.run(cmd, check=True, cwd=ROOT, env=env)
        left = unanswered(_read_json(cache))
        if left <= 0:
            return
        print(f"{script}: {left} boards unanswered after pass {attempt + 1}")
    print(f"{script}: giving up on {left} unanswered boards; reporting what answered")


def scan_all(greenhouse_cache: Path, ats_cache: Path, platforms=PLATFORMS,
             shard: str | None = None) -> None:
    """The scans side by side: different hosts, each throttled on its own."""
    scans = {
        "greenhouse": ("greenhouse_country_boards.py", [], greenhouse_cache, unanswered_greenhouse),
        "workday": ("ats_country_boards.py",
                    ["--platform", "workday", *(["--shard", shard] if shard else [])],
                    ats_cache, unanswered_workday),
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run_scan, *scans[p]) for p in platforms]
        for job in jobs:
            job.result()


def merge_workday_shards(folder: Path, expected: int | None = None) -> dict:
    """One ats cache from the shard caches under `folder` (any depth); {} when none has a board."""
    boards, dead, candidates, dates, files = {}, set(), 0, [], sorted(folder.rglob("*.json"))
    for file in files:
        cache = json.loads(file.read_text())
        state = (cache.get("platforms") or {}).get("workday", {})
        boards.update(state.get("boards", {}))
        dead |= set(state.get("dead", []))
        candidates += state.get("candidates", 0)
        dates.append(cache.get("date"))
    left = candidates - len(set(boards) | dead)
    print(f"workday: merged {len(files)} shard file(s): {len(boards):,} live boards, "
          f"{len(dead):,} not on workday" + (f", {left:,} unanswered" if left > 0 else ""))
    if expected and len(files) < expected:
        print(f"workday: {expected - len(files)} of {expected} shards did not arrive; their "
              f"boards are left out this week")
    if not boards:
        return {}
    return {"date": max(d for d in dates if d), "platforms": {"workday": {
        "boards": boards, "dead": sorted(dead), "candidates": candidates}}}


# ── reports ──────────────────────────────────────────────────────────────────
@dataclass
class Report:
    key: str                       # file stem: greenhouse_spain, workday_asia_ai
    platform: str                  # which seen set its ids belong to
    title: str
    parts: list[str]               # issue body, then comments
    new: int                       # roles listed
    ids: set[str] = field(default_factory=set)   # every matching role open today


def _note(new: int, total: int, ledger: bool) -> str:
    where = "an earlier run of this report already listed" + (
        " or that is in the applied ledger" if ledger else "")
    return (f"**New roles only.** This list leaves out every role {where}: {total - new} of the "
            f"{total} matching roles open today were already known, {new} are new.")


def greenhouse_reports(cache: dict, known: set[str], excluded: set[str],
                       ledger: bool = False) -> list[Report]:
    boards = {b: jobs for b, jobs in cache["boards"].items() if b.lower() not in excluded}
    fresh = {b: [j for j in jobs if greenhouse_id(j["url"]) not in known]
             for b, jobs in boards.items()}
    out = []
    for key, country in gcb.COUNTRIES.items():
        every = [j for _, roles in gcb.rank_boards(boards, country) for j in roles]
        rows = gcb.rank_boards(fresh, country)
        new = sum(len(roles) for _, roles in rows)
        title, body = gcb.render_issue(country, rows, cache, _note(new, len(every), ledger))
        out.append(Report(f"greenhouse_{key}", "greenhouse", title, [body], new,
                          {greenhouse_id(j["url"]) for j in every}))
    return out


def _region_ids(by_country: dict) -> set[str]:
    return {workday_id(j["url"]) for rows in by_country.values() for *_, roles in rows for j in roles}


def workday_reports(cache: dict, known: set[str], excluded: set[str],
                    ledger: bool = False) -> list[Report]:
    state = (cache.get("platforms") or {}).get("workday", {})
    boards = {b: jobs for b, jobs in state.get("boards", {}).items()
              if arr.company_of("workday", b).lower() not in excluded}

    def view(keep) -> dict:
        return {"date": cache.get("date"), "platforms": {"workday": {
            **state, "boards": {b: [j for j in jobs if keep(j)] for b, jobs in boards.items()}}}}

    every_cache = view(lambda j: True)
    fresh_cache = view(lambda j: workday_id(j["url"]) not in known)
    out = []
    for key, role in WORKDAY_LISTS:
        region, countries = arr.REGIONS[key]
        every = _region_ids(arr.collect(every_cache, countries, ["workday"], role))
        by_country = arr.collect(fresh_cache, countries, ["workday"], role)
        new = len(_region_ids(by_country))
        title, parts = arr.render(region, by_country, fresh_cache, ["workday"], role=role,
                                  new_note=_note(new, len(every), ledger))
        out.append(Report(f"workday_{key}_{role}", "workday", title, parts, new, every))
    return out


def write_report(report: Report, out_dir: Path) -> list[Path]:
    files = []
    for i, part in enumerate(report.parts):
        files.append(out_dir / f"{report.key}{'' if i == 0 else f'_part{i + 1}'}.md")
        files[-1].write_text(part)
    return files


def create_issue(title: str, files: list[Path], repo: str | None, label: str | None) -> str:
    """Open the issue from files[0], post the rest as comments; returns its URL."""
    scope = ["--repo", repo] if repo else []
    tag = ["--label", label] if label else []
    done = subprocess.run(["gh", "issue", "create", "--title", title, "--body-file",
                           str(files[0]), *scope, *tag], check=True, capture_output=True, text=True)
    url = done.stdout.strip().splitlines()[-1]
    for extra in files[1:]:
        subprocess.run(["gh", "issue", "comment", url, "--body-file", str(extra)], check=True,
                       capture_output=True)
    return url


# ── cli ──────────────────────────────────────────────────────────────────────
def excluded_boards(args) -> set[str]:
    names = list(args.exclude_board or []) + os.environ.get("BOARD_REPORT_EXCLUDE", "").split(",")
    return {n.strip().lower() for n in names if n.strip()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--skip-scan", action="store_true", help="report from the caches as they are")
    ap.add_argument("--create-issue", action="store_true",
                    help="open the issues with `gh` and remember what they list")
    ap.add_argument("--seed", action="store_true",
                    help="remember every matching role open now; write no report")
    ap.add_argument("--repo", help="owner/name for --create-issue (default: current repo)")
    ap.add_argument("--label", help="label for the issues (must exist)")
    ap.add_argument("--exclude-board", action="append",
                    help="Greenhouse board / Workday tenant to leave out (repeatable; "
                         "also BOARD_REPORT_EXCLUDE, comma separated)")
    ap.add_argument("--only", choices=PLATFORMS, help="scan and report this platform only")
    ap.add_argument("--scan-only", action="store_true", help="scan, then stop: no report")
    ap.add_argument("--shard", metavar="I/N",
                    help="scan only shard I of N of the Workday boards (with --scan-only)")
    ap.add_argument("--workday-shards", metavar="DIR",
                    help="merge the shard caches under DIR into --ats-cache instead of "
                         "scanning Workday")
    ap.add_argument("--expect-shards", type=int, help="how many shard caches DIR should hold")
    ap.add_argument("--seen", default=DEFAULT_SEEN)
    ap.add_argument("--greenhouse-cache", default=gcb.DEFAULT_CACHE)
    ap.add_argument("--ats-cache", default=arr.DEFAULT_CACHE)
    ap.add_argument("--greenhouse-ledger", default=GREENHOUSE_LEDGER)
    ap.add_argument("--ats-ledger", default=ATS_LEDGER)
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    args = ap.parse_args(argv)

    if args.shard and not args.scan_only:
        ap.error("--shard scans a part of the boards: use it with --scan-only, then report "
                 "from the merged parts with --workday-shards")
    platforms = [args.only] if args.only else list(PLATFORMS)
    gh_cache_path, ats_cache_path = Path(args.greenhouse_cache), Path(args.ats_cache)
    to_scan = [] if args.skip_scan else list(platforms)
    if args.workday_shards and "workday" in platforms:
        merged = merge_workday_shards(Path(args.workday_shards), args.expect_shards)
        if not merged:
            print("no Workday shard cache has a live board; nothing reported")
            return 1
        ats_cache_path.parent.mkdir(parents=True, exist_ok=True)
        ats_cache_path.write_text(json.dumps(merged))
        to_scan = [p for p in to_scan if p != "workday"]
    if to_scan:
        try:
            scan_all(gh_cache_path, ats_cache_path, to_scan, args.shard)
        except subprocess.CalledProcessError as exc:
            print(f"scan failed ({exc.cmd[1]}, exit {exc.returncode}); nothing reported")
            return 1
    if args.scan_only:
        return 0
    gh_cache, ats_cache = _read_json(gh_cache_path), _read_json(ats_cache_path)
    workday = (ats_cache.get("platforms") or {}).get("workday", {})
    live = {"greenhouse": gh_cache.get("boards"), "workday": workday.get("boards")}
    if not all(live[p] for p in platforms):
        print("a scan cache has no live boards; nothing reported")
        return 1

    seen_path = Path(args.seen)
    seen = load_seen(seen_path)
    gh_ledger, wd_ledger = ledger_ids(Path(args.greenhouse_ledger), Path(args.ats_ledger))
    excluded = excluded_boards(args)
    reports = []
    if "greenhouse" in platforms:
        reports += greenhouse_reports(gh_cache, seen["greenhouse"] | gh_ledger, excluded,
                                      bool(gh_ledger))
    if "workday" in platforms:
        reports += workday_reports(ats_cache, seen["workday"] | wd_ledger, excluded,
                                   bool(wd_ledger))
    date = datetime.date.today().isoformat()

    if args.seed:
        for report in reports:
            seen[report.platform] |= report.ids
        save_seen(seen_path, seen, date)
        print(f"seeded {seen_path}: {len(seen['greenhouse'])} Greenhouse, "
              f"{len(seen['workday'])} Workday roles")
        return 0

    out_dir = Path(args.out_dir) / date
    out_dir.mkdir(parents=True, exist_ok=True)
    for report in reports:
        if not report.new:
            print(f"{report.key}: no new role, no issue")
        else:
            files = write_report(report, out_dir)
            print(f"{report.title}\n  {report.new} new roles → {files[0]}")
            if args.create_issue:
                print(f"  {create_issue(report.title, files, args.repo, args.label)}")
        if args.create_issue:                     # listed, or already known: either way seen
            seen[report.platform] |= report.ids
            save_seen(seen_path, seen, date)
    return 0


if __name__ == "__main__":
    sys.exit(main())
