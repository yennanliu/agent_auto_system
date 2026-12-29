"""The Résumés page: what ``resume_tailor`` runs produced (job description,
résumé before and after, diff, score, suggestions). Everything is read from the
stored run result; the diff and the TXT/PDF files are made on request, so nothing about a
résumé outlives its run. Same visibility as the runs themselves."""
import json
import threading
from pathlib import PurePath
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlmodel import Session, select

from src.auth import assert_run_visible, require_user
from src.database import get_session
from src.jobapply.tools import resume_report, resume_tailor
from src.models import Job, Run, User

router = APIRouter()
JOB_TYPE = "resume_tailor"
_PDF_SLOTS = threading.BoundedSemaphore(2)      # each PDF starts a browser


def _result(run: Run) -> dict:
    try:
        result = json.loads(run.result or "{}")
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


def _load(run_id: int, session: Session, user: User) -> tuple[Run, Job, dict]:
    run = session.get(Run, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    assert_run_visible(run, user)
    job = session.get(Job, run.job_id)
    if not job or job.job_type != JOB_TYPE:
        raise HTTPException(status_code=404, detail="Not a résumé tailor run")
    return run, job, _result(run)


def _head(run: Run, job: Job | None, result: dict) -> dict:
    return {"id": run.id, "job_name": job.name if job else f"job {run.job_id}", "status": run.status,
            "started_at": run.started_at, "summary": result.get("summary") or result.get("error") or ""}


@router.get("/resume-reports")
def list_reports(limit: int = Query(30, ge=1, le=100), session: Session = Depends(get_session),
                 user: User = Depends(require_user)) -> list[dict]:
    stmt = select(Run, Job).join(Job, Job.id == Run.job_id).where(Job.job_type == JOB_TYPE)
    if not user.is_admin:
        stmt = stmt.where(Run.user_id == user.id)
    rows = session.exec(stmt.order_by(Run.started_at.desc(), Run.id.desc()).limit(limit)).all()
    return [_head(run, job, _result(run)) for run, job in rows]


@router.get("/resume-reports/{run_id}")
def get_report(run_id: int, session: Session = Depends(get_session),
               user: User = Depends(require_user)) -> dict:
    run, job, result = _load(run_id, session, user)
    texts = {r["name"]: r["text"] for r in result.get("resumes") or []}
    jobs = []
    for entry in result.get("jobs") or []:
        base = texts.get(entry.get("variant"))
        diff = None
        if base and entry.get("tailored"):
            others = [(n, t) for n, t in texts.items() if n != entry["variant"]]
            diff = resume_report.diff_resume(base, others, entry["tailored"])
        jobs.append({**entry, "diff": diff})
    return {**_head(run, job, result), "jobs": jobs, "resumes": result.get("resumes") or [],
            "warnings": result.get("warnings") or [], "reviewer_model": result.get("reviewer_model"),
            "reviewer_independent": result.get("reviewer_independent")}


@router.get("/resume-reports/{run_id}/jobs/{index}/resume.{fmt}")
def get_resume_file(run_id: int, index: int, fmt: Literal["txt", "pdf"],
                    session: Session = Depends(get_session),
                    user: User = Depends(require_user)) -> Response:
    _run, _job, result = _load(run_id, session, user)
    entry = next((e for e in result.get("jobs") or [] if e.get("index") == index), None)
    if not entry or not entry.get("tailored"):
        raise HTTPException(status_code=404, detail="No tailored résumé for this job")
    if entry.get("status") != "tailored":
        raise HTTPException(status_code=409, detail="This draft failed the fact check; fix it before sending")
    name = resume_tailor.tailored_name(resume_report.identity_of(entry["tailored"]))
    if fmt == "txt":
        content, media_type = entry["tailored"].encode(), "text/plain; charset=utf-8"
        name = str(PurePath(name).with_suffix(".txt"))
    else:
        with _PDF_SLOTS:
            content = resume_report.resume_pdf(entry["tailored"])
        media_type = "application/pdf"
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
