"""Personal API tokens: ``Authorization: Bearer aas_…`` for scripts and the MCP server.

A token is ``aas_`` + 32 random URL-safe bytes. Only its sha256 is stored (a
high-entropy random token needs no slow hash, and sha256 allows an indexed lookup);
the plain value is shown once, by ``scripts/create_api_token.py``.

A token never has more rights than its user (same allowlist / visibility checks);
``scopes`` narrow it further:

* ``read`` — the GET endpoints the user can already see.
* ``run``  — create / update / delete jobs, trigger and cancel runs,
  send a waiting run its security code
  (``TOKEN_WRITE_ROUTES``). Every other write route refuses tokens.

* ``run:external`` — real submits of side-effecting automations (an apply run
  with ``dry_run: false``). Without it a token can only start dry runs of those
  types (``src/side_effects.py``). It is never part of the default scopes: the
  owner grants it on purpose, per token, with
  ``scripts/create_api_token.py --scopes read,run,run:external``. It needs ``run``.

See doc/mcp-server-design.md §4.1.
"""

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from src.models import ApiToken, User

PREFIX = "aas_"
SCOPES = ("read", "run", "run:external")
EXTERNAL = "run:external"

# Write (non-GET) routes a token with scope ``run`` may call, as (method, route
# template). Fail closed: any other write route answers 403 to a token.
TOKEN_WRITE_ROUTES = frozenset({
    ("POST", "/api/jobs"),
    ("PATCH", "/api/jobs/{job_id}"),
    ("DELETE", "/api/jobs/{job_id}"),
    ("POST", "/api/jobs/{job_id}/run"),
    ("POST", "/api/runs/{run_id}/cancel"),
    ("POST", "/api/runs/{run_id}/security-code"),
    ("DELETE", "/api/runs/{run_id}"),
})

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# last_used_at is written at most this often per token (avoid a write per request).
_TOUCH_EVERY = timedelta(minutes=1)


def tokens_enabled() -> bool:
    """Kill switch: ``API_TOKENS_ENABLED=0`` makes every Bearer request a 401."""
    return os.getenv("API_TOKENS_ENABLED", "1") == "1"


def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def generate() -> tuple[str, str, str]:
    """A new token: ``(plain, sha256 hash, display prefix)``."""
    plain = PREFIX + secrets.token_urlsafe(32)
    return plain, hash_token(plain), plain[:8]


def parse_scopes(raw: str | list[str]) -> list[str]:
    """Validate a scope list (``"read,run"`` or a list). Raises ValueError."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    scopes = [s.strip() for s in items if s and s.strip()]
    if not scopes:
        raise ValueError("at least one scope is required")
    for s in scopes:
        if s not in SCOPES:
            raise ValueError(f"unknown scope {s!r} (valid: {', '.join(SCOPES)})")
    if EXTERNAL in scopes and "run" not in scopes:
        raise ValueError(f"scope {EXTERNAL!r} needs 'run' as well")
    return sorted(set(scopes), key=SCOPES.index)


def token_scopes(token: ApiToken) -> list[str]:
    try:
        parsed = json.loads(token.scopes or "[]")
    except (ValueError, TypeError):
        return []
    return [s for s in parsed if s in SCOPES] if isinstance(parsed, list) else []


def has_scope(token: ApiToken, scope: str) -> bool:
    return scope in token_scopes(token)


def may_submit(token: ApiToken) -> bool:
    """This token was granted real submits of side-effecting automations."""
    return has_scope(token, EXTERNAL)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite returns naive datetimes; everything we store is UTC.
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def lookup(session: Session, plain: str) -> ApiToken | None:
    """The live token for ``plain``, or None if unknown, revoked or expired."""
    if not plain or not plain.startswith(PREFIX):
        return None
    tok = session.exec(select(ApiToken).where(ApiToken.token_hash == hash_token(plain))).first()
    if tok is None or tok.revoked_at is not None:
        return None
    expires = _aware(tok.expires_at)
    if expires is not None and expires <= datetime.now(UTC):
        return None
    return tok


def touch(session: Session, token: ApiToken) -> None:
    """Record use, at most once a minute per token."""
    now = datetime.now(UTC)
    last = _aware(token.last_used_at)
    if last is not None and now - last < _TOUCH_EVERY:
        return
    token.last_used_at = now
    session.add(token)
    session.commit()
    session.refresh(token)


def create(
    session: Session,
    user: User,
    name: str,
    scopes: str | list[str],
    expires_days: int | None = None,
) -> tuple[ApiToken, str]:
    """Create and store a token for ``user``. Returns ``(row, plain)``; the plain
    value is not recoverable afterwards."""
    if not name or not name.strip():
        raise ValueError("a token name is required")
    if expires_days is not None and expires_days <= 0:
        raise ValueError("expires_days must be positive")
    plain, digest, prefix = generate()
    row = ApiToken(
        user_id=user.id,
        name=name.strip(),
        token_hash=digest,
        prefix=prefix,
        scopes=json.dumps(parse_scopes(scopes)),
        expires_at=(datetime.now(UTC) + timedelta(days=expires_days)) if expires_days else None,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row, plain


def public_view(token: ApiToken) -> dict:
    """What the API shows about a token: never the hash."""
    return {
        "id": token.id,
        "user_id": token.user_id,
        "name": token.name,
        "prefix": token.prefix,
        "scopes": token_scopes(token),
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "expires_at": token.expires_at,
        "revoked_at": token.revoked_at,
    }
