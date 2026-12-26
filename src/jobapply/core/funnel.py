"""The bookkeeping every apply run repeats, whatever the site: which postings were
taken and which were passed over (and why), the relevance gate, the "one bad
posting never stops the run" rule, and the counts and wording of the summary.

Each site keeps its own loop — how it pages, paces, reads a posting and submits is
where the sites really differ — and records what happened through one ``Tally``.
Pure: no browser, no network, no ledger.
"""
from collections.abc import Callable

from src.jobapply.core.browser import noop

# An entry with one of these statuses counts toward the run's target.
TAKEN = ("prepared", "submitted")


def clamp(value, top: int) -> int:
    """A run limit (applications, pages) as an int between 1 and ``top``."""
    return max(1, min(int(value), top))


class Tally:
    """What one apply run did, posting by posting.

    ``applied`` holds the entries that count (prepared in a dry run, submitted and
    confirmed in a real one); ``skipped`` holds everything else, each with a
    ``status`` and a ``reason``. ``call`` wraps the relevance judge for a site
    whose loop runs inside a live event loop (``browser.off_loop``)."""

    def __init__(self, log: Callable[[str], None] = noop, *, dry_run: bool = True,
                 call: Callable | None = None):
        self.log = log
        self.dry_run = dry_run
        self.applied: list[dict] = []
        self.skipped: list[dict] = []
        self.scanned = 0
        self.filtered = 0
        self._call = call or (lambda fn, *args: fn(*args))

    def skip(self, item: dict, ref: str, reason: str, *, note: str = "", **extra) -> None:
        """Pass over ``item``. ``note`` is the short form for the log line."""
        item.update(status="skipped", reason=reason, **extra)
        self.log(f"↷ {ref}: {note or reason} — next")
        self.skipped.append(item)

    def failed(self, item: dict, ref: str, exc: BaseException) -> None:
        """An exception on one posting: recorded, and the run carries on."""
        item.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        self.log(f"✗ {ref}: {type(exc).__name__}: {exc}")
        self.skipped.append(item)

    def relevant(self, relevance_fn: Callable[[str, str], tuple[bool, str]], item: dict,
                 ref: str, title: str, meta: str) -> bool:
        """The second gate: ``relevance_fn(title, meta) -> (keep, why)``. A rejected
        posting is recorded as skipped. Fails open — a raising judge must never
        silently drop a good posting."""
        try:
            keep, why = self._call(relevance_fn, title, meta)
        except Exception as exc:  # noqa: BLE001
            self.log(f"⚠ {ref}: relevance filter errored ({exc}); keeping (fail-open)")
            return True
        if not keep:
            self.filtered += 1
            self.skip(item, ref, f"filtered out: {why}" if why else "filtered out by task_filter",
                      filtered=True)
        return bool(keep)

    def record(self, entry: dict) -> bool:
        """File a finished attempt under applied or skipped; True when it counts."""
        taken = entry.get("status") in TAKEN
        (self.applied if taken else self.skipped).append(entry)
        return taken

    @property
    def verb(self) -> str:
        return "prepared (dry-run)" if self.dry_run else "submitted & confirmed"

    def filtered_note(self) -> str:
        """How the summary's count sentence ends."""
        return f" ({self.filtered} filtered by task_filter)." if self.filtered else "."

    def counts(self) -> dict:
        return {
            "applied_count": len(self.applied),
            "submitted_count": sum(1 for e in self.applied if e.get("submitted")),
            "skipped_count": len(self.skipped),
            "filtered_count": self.filtered,
        }
