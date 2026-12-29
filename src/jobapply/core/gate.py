"""The relevance gate's failure policy, shared by every apply flow.

One bad reply from the judge must not drop a good posting, so a failure keeps the
posting (fail-open). A judge that keeps failing is an outage, and keeping then
means applying to everything unfiltered: from ``MAX_FAILURES`` failures in a row
the gate holds postings back instead, until the judge answers again.
With no judge at all (no API key, say) waiting can't help: the flow raises ``NoJudge``
before it opens a site.
Pure: no LLM, no browser; the flow supplies ``ask`` and ``parse``.
"""
from collections.abc import Callable

MAX_FAILURES = 3


class NoJudge(RuntimeError):
    """``task_filter`` is set but no LLM could be loaded, so nothing can be filtered."""

    def __init__(self, reason: object = ""):
        super().__init__(
            "task_filter is set but the LLM that applies it could not be loaded"
            + (f" ({reason})" if reason else "")
            + ". Nothing was applied to. Fix the LLM setup, or clear task_filter to apply "
              "without filtering.")


class RelevanceGate:
    """``gate(title, meta) -> (keep, why)``, the ``relevance_fn`` the apply tools call.

    ``ask(title, meta)`` returns the judge's raw reply; ``parse`` turns it into
    ``{"relevant": bool, "reason": str}`` or None when it is unusable."""

    def __init__(self, ask: Callable[[str, str], str], parse: Callable[[str], dict | None],
                 log: Callable[[str], None], *, noun: str = "job"):
        self._ask, self._parse, self._log, self._noun = ask, parse, log, noun
        self._failures = 0      # in a row
        self.held = 0           # postings skipped because the judge was down

    def __call__(self, title: str, meta: str) -> tuple[bool, str]:
        try:
            text = self._ask(title, meta)
            verdict = self._parse(text)
        except Exception as exc:  # noqa: BLE001 — never fail a posting on the gate
            return self._failed(f"Relevance judge failed ({exc})")
        if verdict is None:
            return self._failed(f"Relevance verdict unparseable ({text[:80]!r})")
        self._failures = 0
        return bool(verdict.get("relevant")), str(verdict.get("reason") or "")

    def _failed(self, problem: str) -> tuple[bool, str]:
        self._failures += 1
        if self._failures < MAX_FAILURES:
            self._log(f"{problem}; keeping {self._noun} (fail-open).")
            return True, ""
        self.held += 1
        self._log(f"{problem}; {self._failures} failures in a row, skipping {self._noun}.")
        return False, f"relevance filter unavailable ({self._failures} failures in a row)"

    def report(self, result: dict) -> None:
        """Add a warning to the run's result when postings were held back."""
        if self.held:
            result["warnings"] = [
                f"Relevance filter kept failing: {self.held} {self._noun}(s) skipped unjudged, "
                "not applied to. Run again once the model works.",
                *(result.get("warnings") or [])]


def report_gate(result: dict, relevance_fn) -> None:
    """``RelevanceGate.report`` for a flow whose gate may be off (None)."""
    if isinstance(relevance_fn, RelevanceGate):
        relevance_fn.report(result)
