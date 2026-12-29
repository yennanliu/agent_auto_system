"""The MCP tools' logic, as plain async functions over an ``AasClient``.

Kept free of MCP types so it is easy to unit-test with a fake client. ``server.py``
wraps each one as a tool and turns ``ApiError`` into a tool error.

The REST server is the real control: these functions only add safe defaults
(merging ``safe_overrides`` into external payloads), waiting and trimming.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from src.mcp_server.client import AasClient

# Duplicated from src.automation.concurrency.ACTIVE_STATUSES on purpose (importing the
# app is not allowed here); tests/unit/test_mcp_tools.py asserts they stay equal.
ACTIVE = frozenset({"pending", "queued", "running"})


class ToolInputError(ValueError):
    """A problem with the tool arguments, reported to the model as a tool error."""


def wait_max_s() -> float:
    return float(os.getenv("AAS_WAIT_MAX_S", "600"))


def _allowed(me: dict, job_type: str) -> bool:
    enabled = set(me.get("enabled_automations") or [])
    if not job_type.startswith("custom:") and job_type not in enabled:
        return False
    if me.get("is_admin"):
        return True
    allowed = me.get("allowed_automations")
    return allowed == "*" or job_type in (allowed or [])


async def list_automations(c: AasClient) -> list[dict]:
    # Sequential on purpose: two parallel token requests both write last_used_at.
    me = await c.me()
    manifest = await c.manifest()
    out = []
    for e in manifest:
        if not _allowed(me, e["job_type"]):
            continue
        overrides = e.get("safe_overrides")
        side = e.get("side_effects", "none")
        out.append({
            "job_type": e["job_type"],
            "name": e["name"],
            "desc": e.get("desc", ""),
            "side_effects": side,
            "dry_run_only_over_mcp": side == "external" and overrides is not None,
            "ui_only": side == "external" and overrides is None,
            "browser": bool(e.get("browser")),
            "has_schema": not e.get("custom_ui"),
        })
    return out


async def describe_automation(c: AasClient, job_type: str) -> dict:
    return await c.schema(job_type)


def _rerun_hint(run_id: int) -> str:
    return (f"This was a dry run: nothing was submitted. To submit for real, the user opens the "
            f"web UI → History, clicks ↺ (re-run) on run #{run_id}, unticks 'Dry run' and "
            "starts it.")


async def _start(c: AasClient, job: dict, *, safe_mode: bool) -> dict:
    run = await c.trigger(job["id"])
    out = {"run_id": run["run_id"], "job_id": job["id"], "status": run["status"],
           "safe_mode": safe_mode}
    if safe_mode:
        out["next_step"] = _rerun_hint(run["run_id"])
    return out


async def run_automation(
    c: AasClient, job_type: str, payload: dict | None, name: str | None = None
) -> dict:
    payload = dict(payload or {})
    meta = await c.schema(job_type)
    safe_mode = False
    if meta.get("side_effects") == "external":
        overrides = meta.get("safe_overrides")
        if overrides is None:
            raise ToolInputError(
                f"{job_type} has no dry-run mode, so it can only be run from the web UI.")
        payload.update(overrides)
        safe_mode = True
    job = await c.create_job(name or f"mcp: {meta.get('name') or job_type}", job_type, payload)
    return await _start(c, job, safe_mode=safe_mode)


async def run_job(c: AasClient, job_id: int) -> dict:
    job = await c.get_job(job_id)
    meta = await c.schema(job["job_type"])
    # The REST guard refuses a real-submit job for a token; say why up front.
    safe_mode = meta.get("side_effects") == "external"
    return await _start(c, job, safe_mode=safe_mode)


async def get_run(c: AasClient, run_id: int, log_tail: int = 20, items: int = 10) -> dict:
    return await c.summary(run_id, log_tail=max(0, min(log_tail, 100)),
                           items=max(0, min(items, 50)))


async def wait_for_run(
    c: AasClient,
    run_id: int,
    timeout_s: float = 120,
    *,
    sleep=asyncio.sleep,
    clock=time.monotonic,
) -> dict:
    budget = max(0.0, min(float(timeout_s), wait_max_s()))
    start = clock()
    deadline = start + budget
    delay = 2.0
    while True:
        s = await c.summary(run_id)
        now = clock()
        if s["status"] not in ACTIVE or now >= deadline:
            return {**s, "timed_out": s["status"] in ACTIVE}
        await sleep(min(delay, max(0.0, deadline - now)))
        delay = 15.0 if clock() - start > 120 else min(delay * 1.5, 5.0)


async def cancel_run(c: AasClient, run_id: int) -> dict:
    return await c.cancel(run_id)


async def list_runs(
    c: AasClient, job_type: str | None = None, status: str | None = None, limit: int = 10
) -> list[dict]:
    rows = await c.runs(job_type=job_type, status=status, limit=max(1, min(limit, 50)))
    return [
        {
            "run_id": r["id"], "job_id": r["job_id"], "job_type": r["job_type"],
            "job_name": r.get("job_name"), "status": r["status"],
            "trigger": r.get("trigger"), "started_at": r.get("started_at"),
            "validation_passed": r.get("validation_passed"), "eval_score": r.get("eval_score"),
        }
        for r in rows
    ]


def as_result(value: Any) -> Any:
    """Tool results must be JSON objects for structured output; wrap lists."""
    return {"items": value} if isinstance(value, list) else value
