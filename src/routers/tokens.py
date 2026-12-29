"""Personal API token management: list and revoke.

Tokens are created with ``scripts/create_api_token.py`` (v1 has no create endpoint).
Both routes need a browser **session**: a token can neither list nor revoke tokens.
Admins see and revoke everyone's; other users only their own.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlmodel import Session, select

from src import api_tokens
from src.auth import request_token, require_user
from src.database import get_session
from src.models import ApiToken, User

router = APIRouter()


def _require_session(request: Request) -> None:
    if request_token(request) is not None:
        raise HTTPException(status_code=403, detail="Token management needs a browser session")


@router.get("/tokens")
def list_tokens(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    _require_session(request)
    stmt = select(ApiToken).order_by(ApiToken.created_at.desc())
    if not user.is_admin:
        stmt = stmt.where(ApiToken.user_id == user.id)
    return [api_tokens.public_view(t) for t in session.exec(stmt).all()]


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(
    token_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(require_user),
):
    _require_session(request)
    tok = session.get(ApiToken, token_id)
    if tok is None or (not user.is_admin and tok.user_id != user.id):
        raise HTTPException(status_code=404, detail="Token not found")
    if tok.revoked_at is None:
        tok.revoked_at = datetime.now(UTC)
        session.add(tok)
        session.commit()
