"""One-time codes a person hands to a running automation.

Some job boards e-mail a code after Submit. The run keeps its browser open and
waits; the person reads the code in their own mailbox and either types it in that
window or sends it with ``POST /api/runs/{run_id}/security-code``, and the waiting
worker thread types it for them.

Held in memory only, handed over once, and never logged. A code is accepted only
while the run is waiting for one, so an old code can't land on the next job.
"""
import re
import threading

from src.logging_setup import get_log_context

_WAITING: dict[int, str | None] = {}    # run id → the code not yet collected
_LOCK = threading.Lock()
_CODE = re.compile(r"[A-Za-z0-9]{4,12}")


def clean(raw: str) -> str:
    """The code without the spaces or dashes a copy from an e-mail brings along,
    or "" when that isn't one."""
    code = re.sub(r"[\s-]+", "", raw or "")
    return code if _CODE.fullmatch(code) else ""


class waiting:  # noqa: N801 — reads as a context manager
    """``with waiting() as take:`` — the current run accepts codes inside the
    block; ``take()`` returns a new one, or "". Outside a run it never does."""

    def __enter__(self):
        self.run_id = get_log_context().get("run_id")
        if self.run_id:
            with _LOCK:
                _WAITING[self.run_id] = None
        return self.take

    def take(self) -> str:
        with _LOCK:
            code = _WAITING.get(self.run_id) if self.run_id else None
            if code:
                _WAITING[self.run_id] = None
        return code or ""

    def __exit__(self, *exc) -> None:
        with _LOCK:
            _WAITING.pop(self.run_id, None)


def submit(run_id: int, code: str) -> bool:
    """Hand ``code`` to ``run_id``. False when that run isn't waiting for one."""
    with _LOCK:
        if run_id not in _WAITING:
            return False
        _WAITING[run_id] = code
    return True
