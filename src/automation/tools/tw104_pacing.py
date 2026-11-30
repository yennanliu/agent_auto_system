"""
One request budget for every tw104_apply run, so concurrency never multiplies
the rate 104 sees.

104 sits behind a bot-protection service that answers a burst of requests from
one IP / one logged-in session with an interstitial instead of the page. Several
tw104_apply runs share the same session and IP (per_type.tw104_apply in
src/config/concurrency.yaml), so per-run waits are not enough: five runs each
pacing themselves still hit 104 five times as often, and when one of them is
challenged the other four keep going and deepen the block.

Every navigation to 104 therefore goes through ``pace()``, which reserves the
next free slot in a small state file shared by all runs (threads under a lock,
processes under an flock on ``<state>.lock``):

  next_at         — the earliest time the next request may go out. Each caller
                    takes ``max(now, next_at)`` and pushes ``next_at`` one
                    jittered interval past it, so N runs share ONE request rate.
  cooldown_until  — set by ``cooldown()`` when any run sees the bot check; every
                    run waits it out before its next request.
  strikes         — consecutive challenges; each one doubles the cooldown, and a
                    clean read (``clear()``) resets it.

The pacer never raises: a broken state file degrades to per-call pacing.
Intervals are tunable with TW104_MIN_INTERVAL_SECS (default 4) and the file
location with TW104_PACING_STATE.
"""
import contextlib
import json
import os
import random
import threading
import time
from collections.abc import Callable

try:  # POSIX advisory file lock; still thread-safe without it
    import fcntl
except ImportError:  # pragma: no cover — Windows
    fcntl = None

DEFAULT_STATE_PATH = "data/tw104_pacing.json"
DEFAULT_MIN_INTERVAL_SECS = 4.0
JITTER = 0.75                  # each interval is min_interval × [1, 1 + JITTER]
COOLDOWN_BASE_SECS = 90.0      # first challenge; doubles per consecutive strike
COOLDOWN_MAX_SECS = 15 * 60.0
_WAIT_CHUNK_SECS = 5.0         # sleep in chunks so cancellation (log) stays responsive
_LOG_WAIT_OVER_SECS = 15.0     # only narrate waits long enough to look like a hang
_HEARTBEAT_SECS = 30.0         # progress line (and cancellation check) during long waits

_LOCK = threading.RLock()


def state_path() -> str:
    return os.getenv("TW104_PACING_STATE", DEFAULT_STATE_PATH)


def min_interval() -> float:
    try:
        return max(0.0, float(os.getenv("TW104_MIN_INTERVAL_SECS", DEFAULT_MIN_INTERVAL_SECS)))
    except ValueError:
        return DEFAULT_MIN_INTERVAL_SECS


@contextlib.contextmanager
def _locked(path: str):
    with _LOCK:
        if fcntl is None:
            yield
            return
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _update(fn: Callable[[dict, float], dict], path: str | None = None) -> dict:
    """Read-modify-write the shared state under the lock; returns the new state.
    Any I/O failure returns ``fn``'s view of an empty state (pace alone)."""
    path = path or state_path()
    now = time.time()
    try:
        with _locked(path):
            data = fn(_read(path), now)
            _write(path, data)
            return data
    except OSError:
        return fn({}, now)


def _sleep(secs: float, log: Callable[[str], None], what: str,
           sleep: Callable[[float], None]) -> None:
    if secs <= 0:
        return
    narrate = secs >= _LOG_WAIT_OVER_SECS
    if narrate:
        log(f"⏳ {what}: waiting {secs:.0f}s before the next 104 request")
    # Count down by what `sleep` was asked for, not the wall clock, so the
    # wait is exactly `secs` of sleep() calls (and a test's no-op sleep is instant).
    left, since_note = secs, 0.0
    while left > 0:
        chunk = min(left, _WAIT_CHUNK_SECS)
        sleep(chunk)
        left -= chunk
        since_note += chunk
        if narrate and since_note >= _HEARTBEAT_SECS and left > 1:
            # A long cooldown still logs now and then — append_log is where a
            # cancelled run's worker thread raises RunCancelled.
            log(f"⏳ {what}: {left:.0f}s left")
            since_note = 0.0


def pace(log: Callable[[str], None] = lambda _m: None,
         sleep: Callable[[float], None] = time.sleep,
         interval: float | None = None, path: str | None = None) -> float:
    """Reserve the next request slot shared by every run, then wait for it.
    Returns the seconds waited."""
    gap = min_interval() if interval is None else interval
    slot: dict = {}

    def reserve(data: dict, now: float) -> dict:
        start = max(now, float(data.get("next_at", 0) or 0),
                    float(data.get("cooldown_until", 0) or 0))
        slot["wait"] = start - now
        slot["cooling"] = float(data.get("cooldown_until", 0) or 0) > now
        return {**data, "next_at": start + gap * (1 + random.uniform(0, JITTER))}

    _update(reserve, path)
    wait = slot.get("wait", 0.0)
    _sleep(wait, log, "104 bot-check cooldown" if slot.get("cooling") else "pacing", sleep)
    return wait


def cooldown(path: str | None = None) -> float:
    """Record a bot-check hit: every run pauses for a cooldown that doubles per
    consecutive strike (capped). Returns the cooldown length in seconds."""
    out: dict = {}

    def strike(data: dict, now: float) -> dict:
        until = float(data.get("cooldown_until", 0) or 0)
        if until > now:
            # Already cooling down: several runs saw the SAME block (they were
            # mid-request when it began). One block is one strike — escalating
            # per observer took the first cooldown from 90s to 15min in seconds.
            out["secs"] = until - now
            return data
        strikes = int(data.get("strikes", 0) or 0) + 1
        secs = min(COOLDOWN_BASE_SECS * 2 ** (strikes - 1), COOLDOWN_MAX_SECS)
        out["secs"] = secs
        return {**data, "strikes": strikes, "cooldown_until": now + secs}

    _update(strike, path)
    return out.get("secs", COOLDOWN_BASE_SECS)


def clear(path: str | None = None) -> None:
    """A page read cleanly: reset the strike counter (keeps any running cooldown)."""
    def reset(data: dict, _now: float) -> dict:
        return {**data, "strikes": 0} if data.get("strikes") else data

    _update(reset, path)
