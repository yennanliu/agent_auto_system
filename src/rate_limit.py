"""In-memory sliding-window rate limit for API-token run triggers.

``API_RUN_RATE_LIMIT`` = ``"<n>/<s|m|h>"`` (default ``30/h``) caps how many runs one
token may start, so a looping LLM client cannot flood the queues. ``0/h`` blocks.

Single-process only: the counters live in this process. Running several uvicorn
workers (or hosts) would give each its own window — move this to the DB / Redis
before scaling out (doc/mcp-server-design.md §8).
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import defaultdict, deque

_UNITS = {"s": 1, "m": 60, "h": 3600}
_DEFAULT = "30/h"

_lock = threading.Lock()
_hits: dict[int, deque[float]] = defaultdict(deque)


def _limit() -> tuple[int, int]:
    raw = (os.getenv("API_RUN_RATE_LIMIT") or _DEFAULT).strip().lower()
    m = re.fullmatch(r"(\d+)\s*/\s*([smh])", raw)
    if not m:
        m = re.fullmatch(r"(\d+)\s*/\s*([smh])", _DEFAULT)
    return int(m.group(1)), _UNITS[m.group(2)]


def check(token_id: int, *, now: float | None = None) -> float | None:
    """Record one run start for ``token_id``. Returns None when allowed, else the
    seconds until the next start is allowed (nothing is recorded then)."""
    limit, window = _limit()
    now = time.monotonic() if now is None else now
    with _lock:
        hits = _hits[token_id]
        while hits and hits[0] <= now - window:
            hits.popleft()
        if len(hits) >= limit:
            # Rounded up: Retry-After is whole seconds, and retrying a fraction early is refused.
            return float(max(1, math.ceil((hits[0] + window - now) if hits else window)))
        hits.append(now)
        return None


def reset() -> None:
    """Forget every window (tests)."""
    with _lock:
        _hits.clear()
