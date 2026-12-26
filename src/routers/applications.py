"""Applications: what was applied to, on which channel, and what still needs the
candidate (issue #208). Reads the ``application`` read model that
``src/jobapply/tracker.py`` derives from run results and the ledger files.

Non-admins see the rows their own runs produced. Rows imported from a ledger
file carry no user, so only admins see those.
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_
from sqlmodel import Session, select

from src.auth import require_admin, require_user
from src.database import get_session
from src.jobapply import tracker
from src.models import Application, User

router = APIRouter()


def _scope(stmt, user: User):
    return stmt if user.is_admin else stmt.where(Application.user_id == user.id)


@router.get("/applications")
def list_applications(
    status: str | None = Query(None, description="one status, or 'attention' for everything that needs you"),
    channel: str | None = None,
    q: str | None = Query(None, max_length=200, description="company or title contains"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
) -> dict:
    conds = []
    if channel:
        conds.append(Application.channel == channel)
    if q and q.strip():
        like = f"%{q.strip()}%"
        conds.append(or_(Application.company.ilike(like), Application.title.ilike(like)))
    # Status tabs count within the channel / search filters, not within each other.
    counts = dict(session.exec(_scope(
        select(Application.status, func.count()).where(*conds).group_by(Application.status), user)).all())
    if status == "attention":
        conds.append(Application.status.in_(tracker.ATTENTION))
    elif status:
        conds.append(Application.status == status)
    total = session.exec(_scope(select(func.count()).select_from(Application).where(*conds), user)).one()
    rows = session.exec(_scope(select(Application).where(*conds), user)
                        .order_by(Application.updated_at.desc(), Application.id.desc())
                        .offset(offset).limit(limit)).all()
    shared = tracker.cross_channel(session, None if user.is_admin else user.id)
    channels = session.exec(_scope(select(Application.channel).distinct(), user)).all()
    return {
        "items": [{**r.model_dump(exclude={"posting_key", "user_id", "ext_ref"}),
                   "cross_channel": r.posting_key in shared} for r in rows],
        "total": total,
        "counts": {s: counts.get(s, 0) for s in tracker.STATUSES},
        "attention": sum(counts.get(s, 0) for s in tracker.ATTENTION),
        "channels": sorted(channels),
    }


@router.post("/applications/sync")
def sync_applications(session: Session = Depends(get_session),
                      _admin: User = Depends(require_admin)) -> dict:
    """Rebuild from every stored run result and the ledger files (idempotent)."""
    return tracker.sync(session)
