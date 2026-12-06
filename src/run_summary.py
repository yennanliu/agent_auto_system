"""A bounded, LLM-friendly view of one run (GET /api/runs/{id}/summary).

A raw run row can be megabytes (thousands of leads, full logs). API callers — the
MCP server above all — need the status, the quality signals and a small sample of
the result, within a fixed byte budget. See doc/mcp-server-design.md §4.6.

Result trimming:

1. ``error`` (if any) and a top-level ``summary`` string are kept (cut to 1000).
2. ``scalars``: other top-level bool / number / short-string values.
3. ``counts``: the length of every top-level list.
4. ``items``: up to ``items`` entries. A spec's ``summary_lists`` picks the lists
   and their order (apply types: ``applied`` before ``skipped``, failed skips
   before ordinary ones); otherwise the largest list. Long strings are cut, nested
   lists become their length, ``skipped`` entries keep only identifying keys.
5. Over budget ⇒ halve ``items``, then drop ``log_tail``, then ``scalars``, then
   cut ``summary`` / ``error`` / ``text`` to 300 characters; ``truncated`` is set
   whenever anything was left out.

Free-form run/job strings (job name, validation reason, models) are cut and
``counts`` keeps at most 20 lists, so the fixed part of the summary is bounded too.
NaN / Infinity in a stored result become null (Starlette refuses to emit them).
"""

from __future__ import annotations

import json
from typing import Any

from src.models import Job, Run

SUMMARY_MAX_BYTES = 8000
_STR_MAX = 300
_TEXT_MAX = 1000
_COUNTS_MAX = 20
_KEY_MAX = 40
# Keys kept for an entry of a "skipped" list: enough to say what and why.
_SKIP_KEYS = ("title", "company", "location", "url", "status", "reason", "board", "platform")


def _parse(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        # NaN / Infinity are valid for json.loads but make the JSON response raise.
        return json.loads(raw, parse_constant=lambda _c: None)
    except (ValueError, TypeError):
        return default


def _cut(value: str, limit: int = _STR_MAX) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _trim(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return _cut(value)
    if isinstance(value, list):
        return len(value) if depth else [_trim(v, depth + 1) for v in value[:5]]
    if isinstance(value, dict):
        if depth > 1:
            return "{…}"
        return {str(k): _trim(v, depth + 1) for k, v in value.items()}
    return value


def _item(entry: Any, list_name: str) -> Any:
    if not isinstance(entry, dict):
        return _trim(entry, 1)
    if list_name == "skipped":
        kept = {k: entry[k] for k in _SKIP_KEYS if k in entry}
        entry = kept or entry
    out = {k: _trim(v, 1) for k, v in entry.items() if k != "answers"}
    out["_list"] = list_name
    return out


def _ordered_items(result: dict, summary_lists: tuple[str, ...], n: int) -> list:
    lists = {k: v for k, v in result.items() if isinstance(v, list)}
    if not lists or n <= 0:
        return []
    names = [k for k in summary_lists if k in lists] or [max(lists, key=lambda k: len(lists[k]))]
    out: list = []
    for name in names:
        entries = lists[name]
        if name == "skipped":  # failures are more interesting than ordinary skips
            entries = sorted(
                entries,
                key=lambda e: 0 if isinstance(e, dict) and e.get("status") == "failed" else 1,
            )
        for entry in entries:
            if len(out) >= n:
                return out
            out.append(_item(entry, name))
    return out


def summarize_result(
    raw: Any, *, items: int, summary_lists: tuple[str, ...] = (), text_max: int = _TEXT_MAX
) -> dict:
    """The trimmed result block (see module docstring)."""
    if not isinstance(raw, dict):
        if raw is None:
            return {"error": None, "counts": {}, "items": [], "truncated": False}
        text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
        return {"error": None, "text": _cut(text, text_max), "counts": {}, "items": [],
                "truncated": len(text) > text_max}
    out: dict[str, Any] = {"error": None}
    cut_text = False
    if raw.get("error") is not None:
        err = str(raw["error"])
        out["error"] = _cut(err, text_max)
        cut_text |= len(err) > text_max
    if isinstance(raw.get("summary"), str):
        out["summary"] = _cut(raw["summary"], text_max)
        cut_text |= len(raw["summary"]) > text_max
    scalars = {
        k: (_cut(v) if isinstance(v, str) else v)
        for k, v in raw.items()
        if k not in ("error", "summary")
        and (isinstance(v, bool | int | float) or (isinstance(v, str) and len(v) <= _STR_MAX))
    }
    if scalars:
        out["scalars"] = scalars
    all_counts = {k: len(v) for k, v in raw.items() if isinstance(v, list)}
    out["counts"] = {
        _cut(k, _KEY_MAX): n for k, n in list(all_counts.items())[:_COUNTS_MAX]
    }
    out["items"] = _ordered_items(raw, summary_lists, items)
    listed = sum(all_counts.values())
    out["truncated"] = (
        cut_text
        or len(all_counts) > len(out["counts"])
        or len(out["items"]) < listed
        or any(isinstance(v, dict) for v in raw.values())
    )
    return out


def _size(obj: Any) -> int:
    return len(json.dumps(obj, default=str, ensure_ascii=False).encode("utf-8"))


def summarize(run: Run, job: Job | None, *, log_tail: int = 20, items: int = 10) -> dict:
    """The bounded summary of ``run`` (target < SUMMARY_MAX_BYTES)."""
    from src.automation import spec

    job_type = job.job_type if job else "unknown"
    s = spec.REGISTRY.get(job_type)
    summary_lists = s.summary_lists if s else ()
    raw = _parse(run.result, None)
    from src.side_effects import is_safe_mode

    safe_mode = is_safe_mode(job_type, _parse(job.payload, {}) if job else {})
    logs = _parse(run.log, [])
    logs = logs if isinstance(logs, list) else []

    def build(n_items: int, n_log: int, with_scalars: bool, text_max: int = _TEXT_MAX) -> dict:
        result = summarize_result(
            raw, items=n_items, summary_lists=summary_lists, text_max=text_max
        )
        if not with_scalars:
            result.pop("scalars", None)
        tail = [
            {"ts": e.get("ts"), "msg": _cut(str(e.get("msg", "")))}
            for e in (logs[-n_log:] if n_log > 0 else [])
            if isinstance(e, dict)
        ]
        return {
            "run_id": run.id,
            "job_id": run.job_id,
            "job_type": job_type,
            "job_name": _cut(job.name, _KEY_MAX * 2) if job and job.name else None,
            "status": run.status,
            "trigger": run.trigger,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "duration_secs": run.duration_secs,
            "quality": {
                "validation_passed": run.validation_passed,
                "validation_reason": (
                    _cut(run.validation_reason) if run.validation_reason else run.validation_reason
                ),
                "eval_score": run.eval_score,
                "eval_confidence": run.eval_confidence,
            },
            "model": {
                "requested": _cut(run.llm_model, _KEY_MAX * 2) if run.llm_model else run.llm_model,
                "served": _cut(run.served_model, _KEY_MAX * 2) if run.served_model else run.served_model,
                "fallback_used": bool(run.fallback_used),
            },
            "cost": {
                "usd": run.cost_usd or 0.0,
                "tokens_in": run.tokens_in or 0,
                "tokens_out": run.tokens_out or 0,
            },
            "safe_mode": safe_mode,
            "log_tail": tail,
            "result": result,
            "links": {
                "full": f"/api/runs/{run.id}",
                "csv": f"/api/runs/{run.id}/leads.csv",
            },
        }

    n_items, n_log, with_scalars, text_max = max(0, items), max(0, log_tail), True, _TEXT_MAX
    out = build(n_items, n_log, with_scalars, text_max)
    while _size(out) > SUMMARY_MAX_BYTES:
        if n_items > 0:
            n_items //= 2
        elif n_log > 0:
            n_log = 0
        elif with_scalars:
            with_scalars = False
        elif text_max > _STR_MAX:
            text_max = _STR_MAX
        else:
            break
        out = build(n_items, n_log, with_scalars, text_max)
        out["result"]["truncated"] = True
    return out
