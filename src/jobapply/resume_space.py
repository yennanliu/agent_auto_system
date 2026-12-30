"""Save a finished ``resume_tailor`` run to the résumé space, a private git repo of
templates and tailored résumés (``RESUME_SPACE_DIR``; off when unset).

The repo's own ``scripts/space.py`` files, commits and pushes; this module only
hands it the result. Only runs whose résumé path is the space's ``templates/``
are saved: the repo is one person's, and other users have their own résumés.
"""
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from sqlmodel import Session

from src.automation.progress import append_log
from src.models import Job, Run

logger = logging.getLogger(__name__)
TIMEOUT_SECS = 90


def _engine():
    from src.database import get_engine
    return get_engine()


def save_run(job_type: str, run_id: int, result: dict) -> None:
    """``AutomationSpec.result_hook`` for ``resume_tailor``. Never raises."""
    try:
        where = os.getenv("RESUME_SPACE_DIR", "").strip()
        if not where:
            return
        root = Path(where).expanduser().resolve()
        with Session(_engine()) as s:
            run = s.get(Run, run_id)
            job = s.get(Job, run.job_id) if run else None
            if not job:
                return
            path = str(json.loads(job.payload).get("resume_path") or "").strip()
            date = run.started_at.date().isoformat()
        if not path or Path(path).expanduser().resolve() != root / "templates":
            return
        script = root / "scripts" / "space.py"
        if not script.is_file():
            append_log(run_id, f"Résumé space: not saved: {script} is missing; the result stays on the Résumés page")
            return
        done = subprocess.run(
            [sys.executable, str(script), "add", "--run", str(run_id), "--date", date, "--sync"],
            input=json.dumps(result), capture_output=True, text=True, timeout=TIMEOUT_SECS, cwd=root)
        said = (done.stdout if done.returncode == 0 else done.stderr or done.stdout).strip().splitlines()
        append_log(run_id, ("Résumé space: " if done.returncode == 0 else "Résumé space: not saved: ")
                   + "; ".join(said[-12:])[:900])
    except Exception as exc:  # noqa: BLE001 — a copy of the result must never break the run
        logger.exception("résumé space failed for run %s", run_id)
        append_log(run_id, f"Résumé space: not saved ({type(exc).__name__})")
