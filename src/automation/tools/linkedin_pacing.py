"""
One request budget for every linkedin_apply run, and a hard stop when LinkedIn
says no.

On 2026-12-23 LinkedIn restricted the account for 8 hours for reading "an
abnormally large amount" of data: 13 runs that day read ~300 listing pages and
~3,800 job cards, most with a posting lookup or a job page load of their own.
The fix is to ask LinkedIn for less — not to look different while asking for as
much. Every listing page, job page and posting lookup goes through ``spend()``,
which keeps, in one state file shared by all runs (see tw104_pacing, whose
locked state file this reuses):

  next_at        — one jittered request rate, however many runs there are.
  spent          — request times in the last 24 h. At the daily budget the run
                   stops with its partial results.
  blocked_until  — set by ``block()`` when LinkedIn restricts the account or
                   throttles us. No run opens LinkedIn before it passes.

``LinkedInStop`` is how a run learns it must stop; callers must let it through
their fail-open handlers. Unlike tw104's pacer this one fails closed: if the
state can't be read or saved, the run stops, because an unrecorded request or
block would leave the account unprotected. LinkedIn publishes no safe rate: the defaults are a
conservative guess from our own history, tunable with LINKEDIN_DAILY_BUDGET,
LINKEDIN_MIN_INTERVAL_SECS and LINKEDIN_BLOCK_MARGIN_HOURS.

Postings are cached too (``cached_posting``), so scheduled runs that see the
same listings every day do not spend the budget on the same lookups again.
"""
import json
import os
import random
import re
import time
from collections.abc import Callable
from datetime import datetime

from src.automation.tools import tw104_pacing as _shared

DEFAULT_STATE_PATH = "data/linkedin_pacing.json"
DEFAULT_DAILY_BUDGET = 250
DEFAULT_MIN_INTERVAL_SECS = 6.0
DEFAULT_BLOCK_MARGIN_HOURS = 12.0  # stay away this long after a restriction lifts
JITTER = 0.75
WINDOW_SECS = 24 * 3600.0
RESTRICTED_FALLBACK_SECS = 24 * 3600.0  # restriction page without a readable end
THROTTLED_SECS = 6 * 3600.0             # HTTP 429 / 999
_MAX_RESTRICTION_SECS = 30 * 24 * 3600.0
POSTING_TTL_SECS = 14 * 24 * 3600.0

THROTTLE_STATUSES = frozenset({429, 999})


class LinkedInStop(Exception):
    """This run must make no further LinkedIn requests."""


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name) or default))
    except ValueError:
        return default


def state_path() -> str:
    return os.getenv("LINKEDIN_PACING_STATE") or DEFAULT_STATE_PATH


def _load() -> dict:
    """The saved state ({} before first use). Raises LinkedInStop when it exists
    but can't be read: a lost block or budget must not look like a fresh start."""
    path = state_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise LinkedInStop(f"LinkedIn pacing state {path} is unreadable ({exc})") from exc
    if not isinstance(data, dict):
        raise LinkedInStop(f"LinkedIn pacing state {path} is not a JSON object")
    return data


def _save(fn: Callable[[dict, float], dict]) -> dict:
    """Read-modify-write the state under the shared lock; returns the new state.
    Raises LinkedInStop when it can't be saved."""
    path = state_path()
    try:
        with _shared._locked(path):
            data = fn(_load(), time.time())
            _shared._write(path, data)
            return data
    except OSError as exc:
        raise LinkedInStop(f"LinkedIn pacing state {path} can't be saved ({exc})") from exc


def postings_path() -> str:
    return os.path.join(os.path.dirname(state_path()), "linkedin_postings.json")


def daily_budget() -> int:
    return int(_env_float("LINKEDIN_DAILY_BUDGET", DEFAULT_DAILY_BUDGET))


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _recent(data: dict, now: float) -> list[float]:
    return [t for t in data.get("spent") or [] if t > now - WINDOW_SECS]


def _blocked(data: dict, now: float) -> str:
    until = float(data.get("blocked_until") or 0)
    if until <= now:
        return ""
    return (f"LinkedIn is off limits until {_when(until)} "
            f"({data.get('blocked_reason') or 'blocked'})")


def _refusal(data: dict, now: float) -> str:
    """Why no request may go out now; "" when one may."""
    if why := _blocked(data, now):
        return why
    spent, budget = _recent(data, now), daily_budget()
    if len(spent) >= budget:
        # The oldest request still inside the budget must age out first.
        frees = f"; next slot {_when(spent[-budget] + WINDOW_SECS)}" if budget else ""
        return f"LinkedIn daily request budget used up ({len(spent)}/{budget} in 24h{frees})"
    return ""


def check() -> None:
    """Raise LinkedInStop when no request may go out — called before a browser
    is even opened."""
    why = _refusal(_load(), time.time())
    if why:
        raise LinkedInStop(why)


def spend(log: Callable[[str], None] = lambda _m: None,
          sleep: Callable[[float], None] = time.sleep) -> None:
    """Reserve one request (budget + the next shared time slot) and wait for it.
    Raises LinkedInStop, spending nothing, when blocked or out of budget."""
    gap = _env_float("LINKEDIN_MIN_INTERVAL_SECS", DEFAULT_MIN_INTERVAL_SECS)
    slot: dict = {}

    def reserve(data: dict, now: float) -> dict:
        slot["why"] = _refusal(data, now)
        if slot["why"]:
            return data
        start = max(now, float(data.get("next_at") or 0))
        slot["wait"] = start - now
        return {**data, "spent": [*_recent(data, now), start],
                "next_at": start + gap * (1 + random.uniform(0, JITTER))}

    _save(reserve)
    if slot["why"]:
        raise LinkedInStop(slot["why"])
    _shared._sleep(slot["wait"], log, "LinkedIn pacing", sleep)
    # Another run may have been blocked while this one waited. Only the block is
    # re-checked: this request is already paid for.
    if why := _blocked(_load(), time.time()):
        raise LinkedInStop(why)


def block(secs: float, reason: str) -> str:
    """Keep every run off LinkedIn for ``secs``; never shortens a block.
    Returns the message for the run that hit it."""
    def mark(data: dict, now: float) -> dict:
        until = now + secs
        if until <= float(data.get("blocked_until") or 0):
            return data
        return {**data, "blocked_until": until, "blocked_reason": reason}

    data = _save(mark)
    return _blocked(data, time.time()) or reason


# ── reading LinkedIn's refusals ──────────────────────────────────────────────

# The zh-TW heading as LinkedIn showed it (2026-12-23): specific enough to trust
# anywhere on the page.
RESTRICTED_RE = re.compile(r"帳戶存取權限已被限制|您的帳戶受限至")
# Guesses at the same notice in other languages. Employers write free text on job
# pages ("your account has been restricted to…"), so these only count in a
# heading or a dialog, never in running text.
RESTRICTED_GUESS_RE = re.compile(
    r"账户访问权限已被限制"
    r"|access to your account (?:has been|is) (?:temporarily )?(?:restricted|limited)"
    r"|your account(?: access)? (?:has been|is) (?:temporarily )?restricted",
    re.IGNORECASE)
_NOTICE_PLACES = ("h1, h2, h3, [role='heading'], dialog, dialog *, "
                  "[role='dialog'], [role='dialog'] *, [role='alertdialog']")
_UNTIL_ZH = re.compile(
    r"受限至\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\D*?(上午|下午)\s*(\d{1,2}):(\d{2})")
_HOURS = re.compile(r"(\d{1,3})\s*(?:小時|小时|hours?)", re.IGNORECASE)


def restriction_secs(notice: str, body: str = "", now: float | None = None) -> float:
    """Seconds until the restriction ends (LinkedIn prints it in the browser's
    timezone, i.e. this machine's). The full end date is unmistakable, so it may
    come from anywhere in ``body``; a bare "8 hours" only from ``notice``, the
    matched element — elsewhere it could be a job's working hours."""
    now = time.time() if now is None else now
    m = _UNTIL_ZH.search(f"{notice}\n{body}")
    if m:
        year, month, day, half, hour, minute = m.groups()
        try:
            end = datetime(int(year), int(month), int(day),
                           int(hour) % 12 + (12 if half == "下午" else 0), int(minute))
            left = end.timestamp() - now
            if 0 < left <= _MAX_RESTRICTION_SECS:
                return left
        except ValueError:
            pass
    m = _HOURS.search(notice)
    if m and int(m.group(1)):
        return int(m.group(1)) * 3600.0
    return RESTRICTED_FALLBACK_SECS


def _visible_match(find: Callable):
    """First visible element of the locator ``find()`` returns, else None (also
    when the page can't be read: that is no evidence of a restriction)."""
    try:
        loc = find()
        for i in range(min(loc.count(), 5)):
            if loc.nth(i).is_visible():
                return loc.nth(i)
    except Exception:  # noqa: BLE001
        pass
    return None


def _text(find: Callable) -> str:
    try:
        return find().inner_text(timeout=5000)
    except Exception:  # noqa: BLE001 — the notice still stands without its text
        return ""


def stop_if_restricted(page) -> None:
    """Block every run and raise when ``page`` shows the restriction notice."""
    hit = (_visible_match(lambda: page.get_by_text(RESTRICTED_RE))
           or _visible_match(lambda: page.locator(_NOTICE_PLACES)
                             .filter(has_text=RESTRICTED_GUESS_RE)))
    if hit is None:
        return
    secs = restriction_secs(_text(lambda: hit), _text(lambda: page.locator("body")))
    margin = _env_float("LINKEDIN_BLOCK_MARGIN_HOURS", DEFAULT_BLOCK_MARGIN_HOURS) * 3600
    raise LinkedInStop(block(secs + margin,
                             "LinkedIn restricted the account"))


def stop_if_throttled(status) -> None:
    """Block every run and raise on an HTTP status that means "slow down"."""
    if status in THROTTLE_STATUSES:
        raise LinkedInStop(block(THROTTLED_SECS, f"LinkedIn answered HTTP {status}"))


# ── posting cache ────────────────────────────────────────────────────────────

def cached_posting(job_id: str) -> dict | None:
    row = _shared._read(postings_path()).get(job_id)
    if isinstance(row, dict) and row.get("at", 0) > time.time() - POSTING_TTL_SECS:
        return row.get("posting")
    return None


def store_posting(job_id: str, posting: dict) -> None:
    def add(data: dict, now: float) -> dict:
        kept = {k: v for k, v in data.items()
                if isinstance(v, dict) and v.get("at", 0) > now - POSTING_TTL_SECS}
        return {**kept, job_id: {"at": now, "posting": posting}}

    _shared._update(add, postings_path())
