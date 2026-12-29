import asyncio
import contextvars
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from src.automation.redact import redact_text

# A Playwright error carries its whole call log; the run log needs the gist.
_MAX_FAILURE_CHARS = 300


def kickoff_crew(crew, inputs: dict):
    """``crew.kickoff(inputs=...)`` that also works inside a running event loop.

    crewai >= 1.14.5's ``AgentExecutor.invoke`` returns a coroutine whenever an
    asyncio loop is running in the calling thread, and the sync kickoff then
    raises. Playwright's sync API keeps such a loop alive, so crews called from
    browser callbacks (relevance gates, screening answers, resume tailoring) must
    run on a fresh, loop-free worker thread. Context vars are carried over. Those
    callbacks catch the error and the gates fail open, so a direct ``.kickoff()``
    would apply to every job unfiltered: flows always call this instead
    (enforced by ``tests/unit/test_flow_utils.py``).
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return crew.kickoff(inputs=inputs)
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, crew.kickoff, inputs=inputs).result()


def extract_usage(result) -> dict:
    """Prompt/completion token counts from a crew or agent kickoff result.

    crewai >= 1.15 keeps the typed ``UsageMetrics`` on ``token_usage`` and turned
    ``usage_metrics`` into a plain dict; older releases exposed the object as
    ``usage_metrics``. Read whichever shape is present so cost tracking never
    silently drops to zero on an upgrade.
    """
    m = getattr(result, "token_usage", None) or getattr(result, "usage_metrics", None)
    if not m:
        return {}
    get = m.get if isinstance(m, dict) else (lambda k, d=None: getattr(m, k, d))
    prompt, completion = get("prompt_tokens", 0), get("completion_tokens", 0)
    return {
        "prompt_tokens":     prompt if isinstance(prompt, int) else 0,
        "completion_tokens": completion if isinstance(completion, int) else 0,
    }


def _llm_tokens(llm) -> tuple[int, int] | None:
    """``(prompt, completion)`` tokens an LLM object has used so far; None when
    it doesn't count them (a test double)."""
    try:
        s = llm.get_token_usage_summary()
        tokens = (s.prompt_tokens or 0, s.completion_tokens or 0)
    except Exception:  # noqa: BLE001 — not a crewai LLM, or no counter
        return None
    return tokens if all(isinstance(t, int) for t in tokens) else None


class UsageMeter:
    """Token usage of a flow that starts several crews.

    crewai counts tokens per LLM object, cumulatively, and a kickoff result reports
    that running total. Adding results up counts the first call again on every later
    one, so the totals are read from the tracked LLMs instead. ``total`` is one dict,
    updated in place."""

    def __init__(self):
        self.total = {"prompt_tokens": 0, "completion_tokens": 0}
        self._llms: list = []

    def track(self, llm):
        """Count ``llm``'s tokens from now on; returns it. None is ignored."""
        if llm is not None and not any(llm is known for known in self._llms):
            self._llms.append(llm)
        return llm

    def add(self, result) -> None:
        """Call after every kickoff that used a tracked LLM."""
        totals = [t for t in map(_llm_tokens, self._llms) if t]
        if totals:
            self.total["prompt_tokens"] = sum(t[0] for t in totals)
            self.total["completion_tokens"] = sum(t[1] for t in totals)
            return
        for key, n in extract_usage(result).items():
            self.total[key] += n


def tool_failure_messages(result) -> list[str]:
    """One human-readable line per tool failure crewai recorded during a kickoff.

    A crew can finish "successfully" after an agent narrates around a failed tool
    call; crewai >= 1.15 records those on ``CrewOutput.tool_failures``. Returns
    ``[]`` for results that don't carry the field. Repeats are folded into one
    line with a count, and long messages are cut.
    """
    failures = getattr(result, "tool_failures", None)
    if not isinstance(failures, list):
        return []
    lines = Counter(f"Tool '{f.tool_name}' failed: {_one_line(f.message)}" for f in failures)
    return [line if n == 1 else f"{line} (×{n})" for line, n in lines.items()]


def is_tool_failure(line) -> bool:
    """Whether a result's warning came from ``tool_failure_messages``."""
    return isinstance(line, str) and line.startswith("Tool '") and "' failed: " in line


def _one_line(message) -> str:
    # Mask first: redact finds header lines by their line start, which joining removes.
    text = " ".join(redact_text(str(message)).split())
    return text if len(text) <= _MAX_FAILURE_CHARS else text[:_MAX_FAILURE_CHARS - 1] + "…"


def parse_json_obj(text: str, key: str) -> dict | None:
    """Best-effort extract a JSON object containing ``key`` from LLM text.
    Tolerates ```json fences and surrounding prose; None if nothing usable."""
    if not text:
        return None
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict) and key in obj:
            return obj
    return None


def parse_verdict(text: str, truthy_words: tuple[str, ...]) -> dict | None:
    """{"relevant": bool, "reason": str} from LLM text; a string ``relevant``
    is true iff it is one of ``truthy_words``. None → caller fails open."""
    obj = parse_json_obj(text, "relevant")
    if obj is not None and isinstance(obj["relevant"], str):
        obj["relevant"] = obj["relevant"].strip().lower() in truthy_words
    return obj
