"""
Employer resolver for ``ats_apply`` (part 3 of doc/remote-boards-apply-design.md).

Remote job boards (Himalayas, Jobicy, Remotive, Remote OK, …) find jobs and say
what type they are, but almost never give the employer's application link, so
their listings come back as manual leads. Most employers post the same job on a
public ATS board under their own name. This module finds that board and turns
the lead into a job-scoped ``BoardRef`` the normal adapter funnel applies to.

Per company (each probed once per run):

  1. candidate tokens: the board's ``company_slug``, else the company name
     (``Grafana Labs`` → ``grafanalabs``, ``grafana-labs``);
  2. the resolver cache (``data/ats_resolver.json``, git-ignored): a known hit
     (7 days) or a known miss (30 days) needs no network;
  3. the board caches the scan scripts write (``data/greenhouse_boards.json``,
     ``data/ats_boards.json``): a token listed there names its platform;
  4. otherwise a live probe: the existing adapters' read-only ``discover()``
     on Greenhouse, Lever, Ashby, Workable, Recruitee and Teamtailor, in that
     order (both token spellings on the first three, the compact one on the
     rest). "No such board" (404) and connection errors are misses; a throttle
     (403 / 429 / …) skips that platform for the rest of the run. A miss is
     cached with the platforms it couldn't ask (throttled, out of budget) and a
     later run asks only those. Companies with the most leads go first.

**The title check is required.** A token alone can name a different company
with the same name (the same failure ``email_collect``'s name corroboration
guards against). A lead resolves only when the board lists a job whose
normalised title equals the lead's title; otherwise it stays a manual lead.
A resolved job still goes through every ``ats_apply`` filter, the ledger and
the "skip rather than guess" answer rules.

Measured live on 45 remote-board companies (Dec 2026): 13 had a board, 11 of
those listed the same title (~24 % of leads).
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
from collections.abc import Callable

from src.automation.tools.ats_common import noop
from src.automation.tools.ats_router import BoardRef

RESOLVER_PLATFORMS = ("greenhouse", "lever", "ashby", "workable", "recruitee", "teamtailor")
_WIDE = ("greenhouse", "lever", "ashby")           # probed with every token spelling
_NARROW = ("workable", "recruitee", "teamtailor")  # compact token only
# Leads from these sources are board listings with a real job title; HN posts
# (a header, not a title) and Seek / JobStreet (applied by seek_apply) are not.
RESOLVABLE_SOURCES = frozenset({"remoteok", "remotive", "weworkremotely", "himalayas", "jobicy",
                                "arbeitnow", "workingnomads"})
DEFAULT_CACHE_PATH = "data/ats_resolver.json"
BOARD_CACHE_PATHS = ("data/greenhouse_boards.json", "data/ats_boards.json")
MAX_COMPANIES = 30          # companies probed live per run (cache answers are free)
MAX_PROBE_REQUESTS = 120    # live discover() calls per run (≈ 2 min worst case)
PROBE_GAP_S = 0.3
HIT_TTL_DAYS = 7
MISS_TTL_DAYS = 30
_THROTTLE = {403, 408, 425, 429, 999}


def enabled() -> bool:
    return os.getenv("ATS_RESOLVER_ENABLED", "1") != "0"


def norm_title(title: str) -> str:
    """Lower-case, punctuation and repeated spaces folded:
    "Civil/Structural  Forensic Engineering" == "civil structural forensic engineering"."""
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def candidate_tokens(company: str, slug: str = "") -> list[str]:
    """Board tokens to try, most likely first: compact (``grafanalabs``) then
    hyphenated (``grafana-labs``), from the board's slug and then the name."""
    out: list[str] = []
    for raw in (slug, company):
        raw = (raw or "").strip().lower()
        if not raw:
            continue
        for tok in (re.sub(r"[^a-z0-9]+", "", raw),
                    re.sub(r"[^a-z0-9]+", "-", raw).strip("-")):
            if tok and tok not in out:
                out.append(tok)
    return out[:3]


# ── caches ───────────────────────────────────────────────────────────────────

def load_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path: str, entries: dict) -> None:
    """Merge ``entries`` into the file (another run may have written it) and
    replace it atomically."""
    merged = {**load_cache(path), **entries}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"   # two runs in one process
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=0, sort_keys=True)
    os.replace(tmp, path)


def cached(entry: dict | None, today: datetime.date) -> tuple[bool, str | None]:
    """(fresh?, platform or None for a known miss) for one cache entry."""
    if not isinstance(entry, dict):
        return False, None
    try:
        age = (today - datetime.date.fromisoformat(entry.get("at", ""))).days
    except (TypeError, ValueError):                    # hand-edited / half-written entry
        return False, None
    platform = entry.get("platform") or None
    return age < (HIT_TTL_DAYS if platform else MISS_TTL_DAYS), platform


def load_board_caches(paths=BOARD_CACHE_PATHS) -> dict[str, set[str]]:
    """platform → board tokens known live, from the scan scripts' caches
    (``greenhouse_boards.json``: ``{"boards": {token: …}}``;
    ``ats_boards.json``: ``{"platforms": {platform: {"boards": {token: …}}}}``).
    Missing or unreadable files are simply skipped."""
    known: dict[str, set[str]] = {p: set() for p in RESOLVER_PLATFORMS}
    for path in paths:
        data = load_cache(path)
        if isinstance(data.get("boards"), dict):
            known["greenhouse"].update(t.lower() for t in data["boards"])
        for platform, entry in (data.get("platforms") or {}).items():
            if platform in known and isinstance(entry, dict):
                known[platform].update(t.lower() for t in entry.get("boards") or {})
    return known


# ── resolve ──────────────────────────────────────────────────────────────────

def _status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


class _Run:
    """One run's probing state: budgets, throttled platforms, cache writes."""

    def __init__(self, client, adapters, discover, cache, known, log, sleep, today):
        self.client, self.adapters, self.discover = client, adapters, discover
        self.cache, self.known, self.log, self.sleep, self.today = cache, known, log, sleep, today
        self.platforms = [p for p in RESOLVER_PLATFORMS if p in adapters]
        self.requests = self.companies = 0
        self.blocked: set[str] = set()          # platforms that throttled us this run
        self.writes: dict[str, dict] = {}
        self.warnings: list[str] = []

    def _spent(self) -> bool:
        return self.requests >= MAX_PROBE_REQUESTS or self.blocked >= set(self.platforms)

    def _list(self, platform: str, token: str) -> list[dict] | None:
        """The board's jobs, or None when there is no such board (or it can't
        be listed). Counts against the request budget."""
        if self.requests:
            self.sleep(PROBE_GAP_S)
        self.requests += 1
        try:
            return self.discover(self.adapters[platform], self.client, BoardRef(platform, token))
        except Exception as exc:  # noqa: BLE001 — a miss, unless it's a throttle
            if _status(exc) in _THROTTLE:
                self.blocked.add(platform)
                self.warnings.append(f"resolver: {platform} throttled us (HTTP {_status(exc)}); "
                                     f"skipped {platform} for the rest of this run")
                self.log(f"⚠ resolver: {platform} answered HTTP {_status(exc)} — skipping it")
            return None

    def _remember(self, token: str, platform: str | None, unasked=()) -> None:
        entry = {"platform": platform, "at": self.today.isoformat()}
        if unasked:
            entry["unasked"] = list(unasked)      # a miss on the rest; ask these next run
        self.writes[token] = self.cache[token] = entry

    def board(self, company: str, slug: str) -> tuple[str, str, list[dict]] | None:
        """(platform, token, jobs) of the company's ATS board, or None."""
        tokens = candidate_tokens(company, slug)
        unknown: list[str] = []
        partial: dict[str, list[str]] = {}     # known miss on some platforms; ask the rest
        # 1. What the caches already know: list that board, never probe blindly.
        for token in tokens:
            entry = self.cache.get(token)
            fresh, platform = cached(entry, self.today)
            if fresh and platform is None:
                left = [p for p in self.platforms if p in (entry.get("unasked") or ())]
                if left:
                    partial[token] = left
                continue                                       # known miss
            if not fresh:
                platform = next((p for p in self.platforms if token in self.known.get(p, ())), None)
            if not platform:
                unknown.append(token)
            elif platform in self.platforms and platform not in self.blocked and not self._spent():
                jobs = self._list(platform, token)
                if jobs is not None:
                    self._remember(token, platform)
                    return platform, token, jobs
        # 2. Probe the rest live, within the run's budgets. Both spellings on
        # the big three; Workable / Recruitee / Teamtailor get the compact one
        # (each probe there costs more, and Workable throttles early).
        if not (unknown or partial) or self.companies >= MAX_COMPANIES or self._spent():
            return None
        self.companies += 1
        # One line per company: progress for the user and, as every log line
        # is, a point where an aborted run stops.
        self.log(f"resolver: looking up {company}'s ATS board")
        plan = [(p, t) for p in _WIDE if p in self.platforms for t in unknown]
        if unknown:
            plan += [(p, unknown[0]) for p in _NARROW if p in self.platforms]
        plan += [(p, t) for t, left in partial.items() for p in left]
        asked: set[tuple[str, str]] = set()
        for platform, token in plan:
            if platform in self.blocked or self._spent():
                continue                                       # not asked: not a miss
            jobs = self._list(platform, token)
            if jobs is not None:
                self._remember(token, platform)
                return platform, token, jobs
            if platform not in self.blocked:
                asked.add((platform, token))
        # A miss is cached with the platforms it couldn't ask (throttled, out of
        # budget), so a later run asks only those; nothing asked = nothing known.
        for token in dict.fromkeys(t for _p, t in plan):
            mine = [p for p, t in plan if t == token]
            unasked = [p for p in mine if (p, token) not in asked]
            if len(unasked) < len(mine):
                self._remember(token, None, unasked)
        return None


def resolve_employers(client, leads: list[dict], adapters: dict, discover: Callable, *,
                      log: Callable = noop, cache_path: str | None = None,
                      board_cache_paths=BOARD_CACHE_PATHS, sleep: Callable = time.sleep,
                      today: datetime.date | None = None) -> dict:
    """Turn board leads into job refs on the employer's own ATS board.

    ``discover(adapter, client, ref)`` lists a board (``ats_apply_tool``'s
    ``discover_with_hint``). Returns ``{"refs", "resolved", "manual",
    "warnings", "leads"}``: the job refs to add as sourced refs, one record per
    resolved lead, the leads still to apply by hand, any warnings, and the
    lead behind each ref (to give back if the ref picks no job)."""
    cache_path = cache_path or os.getenv("ATS_RESOLVER_CACHE", DEFAULT_CACHE_PATH)
    candidates = [m for m in leads if m.get("source") in RESOLVABLE_SOURCES
                  and m.get("company") and m.get("title")]
    if not candidates:
        return {"refs": [], "resolved": [], "manual": list(leads), "warnings": [], "leads": {}}
    run = _Run(client, adapters, discover, load_cache(cache_path), load_board_caches(board_cache_paths),
               log, sleep, today or datetime.date.today())

    def company_key(lead: dict) -> str:
        return norm_title(lead["company"]) or lead["company"]

    # Look companies up most-leads-first: one board can resolve many leads, and
    # the probe budget runs out long before a long lead list does.
    counts: dict[str, int] = {}
    for lead in candidates:
        counts[company_key(lead)] = counts.get(company_key(lead), 0) + 1
    first = {}
    for lead in candidates:
        first.setdefault(company_key(lead), lead)
    boards: dict[str, tuple[str, str, list[dict]] | None] = {}
    for key in sorted(first, key=lambda k: -counts[k]):
        boards[key] = run.board(first[key]["company"], first[key].get("company_slug", ""))
    refs: list[BoardRef] = []
    lead_for: dict[BoardRef, dict] = {}
    resolved: list[dict] = []
    manual: list[dict] = []
    wanted = {id(m) for m in candidates}
    for lead in leads:
        if id(lead) not in wanted:
            manual.append(lead)
            continue
        hit = boards[company_key(lead)]
        job = None
        if hit:
            want = norm_title(lead["title"])
            job = next((j for j in hit[2] if j.get("job_id") and norm_title(j.get("title", "")) == want), None)
        if job is None:
            manual.append(lead)
            continue
        platform, token, _jobs = hit
        ref = BoardRef(platform, token, str(job["job_id"]), job.get("region", "") or "")
        if ref in refs:
            continue                                           # same job listed twice
        refs.append(ref)
        lead_for[ref] = lead
        resolved.append({"source": lead["source"], "company": lead["company"], "title": lead["title"],
                         "source_url": lead.get("source_url") or lead.get("url", ""),
                         "board": f"{platform}:{token}", "job_id": ref.job_id,
                         "url": job.get("url", ""), "employment_types": lead.get("employment_types", [])})

    if run.writes:
        try:
            save_cache(cache_path, run.writes)
        except OSError as exc:
            run.warnings.append(f"resolver: could not save its cache ({exc})")
    log(f"resolver: {len(resolved)} of {len(candidates)} board lead(s) found on the employer's ATS "
        f"({run.requests} lookup(s))")
    return {"refs": refs, "resolved": resolved, "manual": manual, "warnings": run.warnings,
            "leads": lead_for}
