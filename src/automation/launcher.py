"""Shared entry point for starting a Run in the background.

Both the HTTP trigger endpoint (``routers/runs.py``) and the cron scheduler
(``scheduler.py``) create a Run row and spawn the executor task through here, so
the create → asyncio task → register sequence lives in exactly one place.
"""
import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime

from sqlmodel import Session

from src.automation import concurrency
from src.automation.progress import append_log
from src.automation.registry import register, unregister
from src.database import get_engine
from src.logging_setup import log_context
from src.models import Run

logger = logging.getLogger(__name__)


def _set_queued(run_id: int, queued: bool) -> None:
    """Flip a run between ``pending`` and ``queued`` (no-op if it already moved on).

    Leaving the queue also resets ``started_at`` so durations measure execution,
    not time spent waiting for a slot.
    """
    src, dst = ("pending", "queued") if queued else ("queued", "pending")
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        if run is None or run.status != src:
            return
        run.status = dst
        if not queued:
            run.started_at = datetime.now(UTC)
        s.add(run)
        s.commit()


def _fail_unstarted(run_id: int, exc: BaseException) -> None:
    """Mark a run that never reached ``execute_run`` as failed (best effort).

    Without this, an error while classifying/queueing would leave the row
    pending/queued forever — blocking that job's schedule (no-overlap) and
    impossible to cancel or delete, since its task is gone.
    """
    try:
        with Session(get_engine()) as s:
            run = s.get(Run, run_id)
            if run is None or run.status not in concurrency.ACTIVE_STATUSES:
                return
            run.status = "failed"
            run.result = json.dumps({"error": f"Failed to start run: {exc}"[:500]})
            run.finished_at = datetime.now(UTC)
            s.add(run)
            s.commit()
    except Exception:  # noqa: BLE001 — never mask the original error
        logger.exception("run_id=%d: could not mark unstarted run as failed", run_id)


async def _run_in_background(run_id: int, job_type: str, payload: dict) -> None:
    # Imported lazily to avoid pulling the whole crewai/executor stack at module
    # import time (keeps app startup and test collection fast).
    from src.automation.executor import execute_run
    started = False
    try:
        queued = False
        async with contextlib.AsyncExitStack() as held:
            for sem, reason in concurrency.gates_for(job_type, payload):
                # No await between locked() and acquire(), so this check cannot race.
                if sem.locked():
                    if not queued:
                        _set_queued(run_id, True)
                        queued = True
                    append_log(run_id, f"Queued — {reason}")
                    logger.info("run_id=%d queued (%s)", run_id, reason)
                # Cancelling a queued run raises CancelledError out of acquire();
                # the cancel endpoint has already marked the row, and the exit
                # stack releases any gate already held.
                await held.enter_async_context(sem)
            if queued:
                _set_queued(run_id, False)
            started = True
            await execute_run(run_id, job_type, payload)
    except Exception as exc:
        # execute_run records its own failures; only a run that never got that far
        # needs its row closed here.
        if not started:
            logger.exception("run_id=%d failed before it started", run_id)
            _fail_unstarted(run_id, exc)
        else:
            raise
    finally:
        unregister(run_id)


def launch_run(
    job_id: int,
    job_type: str,
    payload: dict,
    user_id: int | None,
    *,
    trigger: str = "manual",
    api_token_id: int | None = None,
) -> int:
    """Create a pending Run and spawn its executor task. Returns the new run_id.

    Must be called from within the running event loop (asyncio.create_task).
    The task waits for a slot in its automation's own queue, then a global
    per-class slot (see ``concurrency.py``); a run that has to wait shows as
    ``queued`` until it gets both.
    ``trigger`` ("manual" | "schedule" | "api") and ``api_token_id`` are audit
    fields, stored on the Run row and recorded in the log.
    """
    with Session(get_engine()) as s:
        run = Run(
            job_id=job_id, status="pending", user_id=user_id,
            trigger=trigger, api_token_id=api_token_id,
        )
        s.add(run)
        s.commit()
        s.refresh(run)
        run_id = run.id

    # A task copies the context at creation, so binding around create_task hands
    # these ids to the run (execute_run adds run_id/job_type inside the task)
    # without leaking them into the caller's request / scheduler context.
    with log_context(run_id=run_id, job_id=job_id, job_type=job_type, user_id=user_id):
        task = asyncio.create_task(_run_in_background(run_id, job_type, payload))
        register(run_id, task)
        logger.info(
            "Launched run_id=%d job_id=%d (%s, trigger=%s)", run_id, job_id, job_type, trigger
        )
    return run_id


def relaunch_run(run_id: int, job_type: str, payload: dict) -> None:
    """Spawn the executor task for an EXISTING Run (resume after a restart).

    Same task → register path as ``launch_run``, minus creating the row. Must be
    called from within the running event loop.
    """
    task = asyncio.create_task(_run_in_background(run_id, job_type, payload))
    register(run_id, task)
    logger.info("Re-launched run_id=%d (%s, trigger=resume)", run_id, job_type)
