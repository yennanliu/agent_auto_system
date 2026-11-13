import os
from pathlib import Path

from dotenv import load_dotenv
from sqlmodel import Session, create_engine

load_dotenv()

_db_url = os.getenv("DATABASE_URL", "sqlite:///./data/auto.db")
# check_same_thread is a SQLite-only driver option; other drivers reject it.
_connect_args = {"check_same_thread": False} if _db_url.startswith("sqlite") else {}
engine = create_engine(_db_url, connect_args=_connect_args)


def get_engine():
    return engine


def init_db():
    """Bring the database to the latest schema. Runs on every startup; idempotent.

    Schema changes live in Alembic revisions under ``src/migrations/versions/`` —
    see ``src/migrations/__init__.py`` for the fresh / legacy / versioned handling.
    """
    if _db_url.startswith("sqlite:///./"):
        Path("data").mkdir(exist_ok=True)
    from src.migrations import run_migrations
    run_migrations(engine)


def reconcile_stale_runs(exclude_ids=()) -> int:
    """Mark any runs stuck in pending/queued/running as failed (e.g. after server restart).

    ``exclude_ids`` are runs about to be resumed from a checkpoint instead
    (chosen by ``src.automation.resume``); they are left untouched.
    """
    from sqlalchemy import bindparam, text
    error = '{"error": "Server restarted while run was in progress"}'
    sql = "UPDATE run SET status='failed', result=:result WHERE status IN ('running', 'pending', 'queued')"
    params: dict = {"result": error}
    stmt = text(sql)
    if exclude_ids:
        stmt = text(sql + " AND id NOT IN :keep").bindparams(bindparam("keep", expanding=True))
        params["keep"] = list(exclude_ids)
    with engine.connect() as conn:
        result = conn.execute(stmt, params)
        conn.commit()
        return result.rowcount


def get_session():
    with Session(engine) as session:
        yield session
