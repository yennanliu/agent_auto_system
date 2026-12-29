import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select

from src.auth import assert_can_run, request_token, require_user
from src.auth import assert_job_visible as _assert_job_visible
from src.auth import assert_run_visible as _assert_run_visible
from src.automation.cron_utils import is_valid_cron, next_fire, normalize_cron
from src.automation.flow_steps import (
    run_step_logs,
    step_labels,
    step_states,
)
from src.automation.payload_validation import validate_payload
from src.database import get_session
from src.models import Job, Run, User

logger = logging.getLogger(__name__)
router = APIRouter()


class JobCreate(BaseModel):
    name: str
    job_type: str = "google_form_fill"
    payload: dict
    schedule: str | None = None  # cron expression, e.g. "0 8 * * *"


class JobUpdate(BaseModel):
    name: str | None = None
    # Sentinel-free: `schedule=None` clears the schedule; omit the field to leave
    # it unchanged. Pydantic's model_fields_set distinguishes the two.
    schedule: str | None = None


def _validated_schedule(schedule: str | None) -> str | None:
    """Normalize + validate a cron schedule. Empty → None (manual only)."""
    if schedule is None or not str(schedule).strip():
        return None
    if not is_valid_cron(schedule):
        raise HTTPException(status_code=400, detail=f"Invalid cron expression: {schedule!r}")
    return normalize_cron(schedule)


def _refuse_token_schedule(request: Request) -> None:
    """Schedules are UI-only: a wrong schedule repeats a side effect every day."""
    if request_token(request) is not None:
        raise HTTPException(
            status_code=403, detail="Schedules cannot be set with an API token; use the web UI"
        )


def _guard_side_effects(job_type: str, payload: dict, token=None) -> None:
    """API tokens may only store / run dry runs of side-effecting types (§4.4.1),
    unless the owner granted the token ``run:external``."""
    from src.api_tokens import may_submit
    from src.side_effects import decide

    if token is not None and may_submit(token):
        return
    decision = decide(job_type, payload)
    if not decision.allowed:
        raise HTTPException(
            status_code=403, detail={"code": decision.code, "message": decision.reason}
        )


def _check_payload(data: JobCreate, *, strict: bool) -> None:
    """Validate the payload against the job type's schema (payload_validation.py).

    Token requests are strict (422 with a fixable error list). Browser sessions only
    log the problems, so the hand-written UI forms keep working unchanged.
    """
    errors = validate_payload(data.job_type, data.payload, strict=strict)
    if not errors:
        return
    if strict:
        raise HTTPException(
            status_code=422, detail={"code": "invalid_payload", "errors": errors}
        )
    logger.warning(
        "Payload for %s does not match its schema (session request, accepted): %s",
        data.job_type, "; ".join(f"{e['path']}: {e['message']}" for e in errors[:5]),
    )


def _matching_api_job(session: Session, user: User, data: JobCreate) -> Job | None:
    """An API job of this user with the same type and payload, to reuse instead of
    piling up one-off rows (doc/mcp-server-design.md §4.7)."""
    candidates = session.exec(
        select(Job).where(
            Job.created_by == user.id,
            Job.source == "api",
            Job.job_type == data.job_type,
            Job.schedule.is_(None),
        ).order_by(Job.id.desc())
    ).all()
    for job in candidates:
        try:
            if json.loads(job.payload) == data.payload:
                return job
        except (ValueError, TypeError):
            continue
    return None


@router.get("/jobs")
def list_jobs(
    include_api: bool = False,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    stmt = select(Job).order_by(Job.created_at.desc())
    if not user.is_admin:
        stmt = stmt.where(Job.created_by == user.id)  # users see only their own jobs
    if not include_api:
        stmt = stmt.where(Job.source != "api")  # API (MCP) one-offs are hidden by default
    return session.exec(stmt).all()


@router.post("/jobs", status_code=201)
def create_job(
    data: JobCreate,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    assert_can_run(user, data.job_type)
    token = request_token(request)
    _check_payload(data, strict=token is not None)
    if token is not None:
        _guard_side_effects(data.job_type, data.payload, token)
        if data.schedule:
            _refuse_token_schedule(request)
        existing = _matching_api_job(session, user, data)
        if existing is not None:
            response.status_code = 200  # reused, not created
            return existing
    schedule = _validated_schedule(data.schedule)
    job = Job(
        name=data.name,
        job_type=data.job_type,
        payload=json.dumps(data.payload),
        schedule=schedule,
        created_by=user.id,
        source="api" if token is not None else "ui",
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


@router.get("/jobs/{job_id}")
def get_job(
    job_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_visible(job, user)
    return job


@router.patch("/jobs/{job_id}")
def update_job(
    job_id: int,
    data: JobUpdate,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_visible(job, user)
    assert_can_run(user, job.job_type)
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        job.name = data.name
    if "schedule" in fields:
        _refuse_token_schedule(request)
        job.schedule = _validated_schedule(data.schedule)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


@router.delete("/jobs/{job_id}", status_code=204)
def delete_job(
    job_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_visible(job, user)
    session.delete(job)
    session.commit()


@router.get("/schedules")
def list_schedules(
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    """Jobs with a cron schedule (a non-admin's own; all for admins), plus next
    fire time and last-run summary."""
    stmt = select(Job).where(Job.schedule.is_not(None)).order_by(Job.created_at.desc())
    if not user.is_admin:
        stmt = stmt.where(Job.created_by == user.id)
    jobs = session.exec(stmt).all()
    if not jobs:
        return []

    job_ids = [j.id for j in jobs]
    # Run counts per job — DB-side aggregation (no full-table load into memory).
    run_counts = {
        job_id: cnt
        for job_id, cnt in session.exec(
            select(Run.job_id, func.count(Run.id))
            .where(Run.job_id.in_(job_ids))
            .group_by(Run.job_id)
        ).all()
    }
    # Latest run per job: fetch only the max-id row per job (id is monotonic, so
    # max id == most recent), then hydrate just those rows.
    subq = (
        select(func.max(Run.id))
        .where(Run.job_id.in_(job_ids))
        .group_by(Run.job_id)
        .subquery()
    )
    last_run = {
        r.job_id: r
        for r in session.exec(select(Run).where(Run.id.in_(select(subq)))).all()
    }

    now = datetime.now(UTC)
    out = []
    for j in jobs:
        try:
            nxt = next_fire(j.schedule, now).isoformat() if is_valid_cron(j.schedule) else None
        except ValueError:
            nxt = None
        lr = last_run.get(j.id)
        out.append({
            "job_id": j.id,
            "name": j.name,
            "job_type": j.job_type,
            "schedule": j.schedule,
            "valid": is_valid_cron(j.schedule),
            "next_run_at": nxt,
            "run_count": run_counts.get(j.id, 0),
            "last_run": {
                "id": lr.id, "status": lr.status,
                "started_at": lr.started_at, "finished_at": lr.finished_at,
            } if lr else None,
        })
    return out


def _run_step_states(job_type: str, run: Run) -> list[dict]:
    try:
        logs = json.loads(run.log) if run.log else []
    except (json.JSONDecodeError, TypeError):
        logs = []
    return step_states(job_type, logs, run.status)


def _build_grid(job_type: str, runs_desc: list[Run], job_names: dict[int, str]) -> dict:
    """Shared grid builder: ordered ``task_names`` (rows) + per-run step states
    (columns). ``runs_desc`` is newest-first; the grid is emitted oldest→newest so
    it reads left-to-right by time."""
    # Fixed rows come from the flow definition; pipeline rows are per-run dynamic,
    # so we take the union (longest wins) across the returned runs.
    task_names = step_labels(job_type)
    run_rows = []
    for r in reversed(runs_desc):
        steps = _run_step_states(job_type, r)
        if job_type == "pipeline" and len(steps) > len(task_names):
            task_names = [s["name"] for s in steps]
        run_rows.append({
            "run_id": r.id,
            "job_id": r.job_id,
            "job_name": job_names.get(r.job_id, f"job {r.job_id}"),
            "status": r.status,
            "started_at": r.started_at,
            "finished_at": r.finished_at,
            "duration_secs": r.duration_secs,
            "steps": steps,
        })
    return {"task_names": task_names, "runs": run_rows}


@router.get("/overview")
def overview_index(
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    """Automation types that have at least one run, with run counts + last status.

    Drives the Task Overview left-hand list: one entry per automation (job_type),
    so all runs of the same automation can be compared together on one grid.
    """
    stmt = (
        select(
            Job.job_type,
            func.count(Run.id),
            func.max(Run.started_at),
        )
        .join(Run, Run.job_id == Job.id)
        .group_by(Job.job_type)
    )
    if not user.is_admin:
        stmt = stmt.where(Run.user_id == user.id)  # same scoping as GET /runs
    rows = session.exec(stmt).all()
    out = [
        {"job_type": jt, "run_count": n, "last_run_at": last}
        for jt, n, last in rows
    ]
    out.sort(key=lambda r: r["run_count"], reverse=True)
    return out


@router.get("/overview/{job_type}")
def automation_overview(
    job_type: str,
    limit: int = 40,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    """Airflow-style grid for ALL runs of one automation type (across every job of
    that type), so runs can be compared side by side. Columns = runs, rows = steps.
    """
    limit = max(1, min(limit, 200))
    jobs = session.exec(select(Job).where(Job.job_type == job_type)).all()
    job_names = {j.id: j.name for j in jobs}

    runs: list[Run] = []
    if job_names:
        stmt = select(Run).where(Run.job_id.in_(list(job_names)))
        if not user.is_admin:
            stmt = stmt.where(Run.user_id == user.id)  # same scoping as GET /runs
        runs = list(session.exec(
            stmt.order_by(Run.id.desc())  # monotonic recency; NULL-safe across SQLite/Postgres
            .limit(limit)
        ).all())

    grid = _build_grid(job_type, runs, job_names)
    return {"job_type": job_type, **grid}


@router.get("/runs/{run_id}/steps")
def run_steps(
    run_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    """Per-step breakdown of a single run: each step's name, status, and the log
    entries emitted during it. Powers the Task Overview drill-down (click a cell)."""
    run = session.get(Run, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    _assert_run_visible(run, user)
    job = session.get(Job, run.job_id)
    job_type = job.job_type if job else "unknown"
    try:
        logs = json.loads(run.log) if run.log else []
    except (json.JSONDecodeError, TypeError):
        logs = []
    return {
        "run_id": run_id,
        "job_type": job_type,
        "status": run.status,
        "steps": run_step_logs(job_type, logs, run.status),
    }


@router.get("/jobs/{job_id}/overview")
def job_overview(
    job_id: int,
    limit: int = 30,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    """Airflow-style grid data for a single job: recent runs × per-step status."""
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_visible(job, user)
    limit = max(1, min(limit, 100))

    runs = list(session.exec(
        select(Run).where(Run.job_id == job_id).order_by(Run.id.desc()).limit(limit)
    ).all())

    grid = _build_grid(job.job_type, runs, {job.id: job.name})
    return {
        "job": {"id": job.id, "name": job.name, "job_type": job.job_type, "schedule": job.schedule},
        **grid,
    }
