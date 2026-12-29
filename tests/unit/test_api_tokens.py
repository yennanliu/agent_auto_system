"""Personal API tokens: generation, hashing, scopes, lookup (src/api_tokens.py)."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session

from src import api_tokens
from src.models import ApiToken, User


@pytest.fixture
def user(db_session: Session) -> User:
    u = User(username="u", is_active=True)
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def test_generate_shape_and_hash():
    plain, digest, prefix = api_tokens.generate()
    assert plain.startswith("aas_") and len(plain) > 40
    assert prefix == plain[:8]
    assert digest == api_tokens.hash_token(plain) and digest != plain
    assert api_tokens.generate()[0] != plain


@pytest.mark.parametrize("raw,expected", [
    ("read", ["read"]),
    ("run,read", ["read", "run"]),
    (["read", "read", " run "], ["read", "run"]),
    ("run:external,run,read", ["read", "run", "run:external"]),
])
def test_parse_scopes(raw, expected):
    assert api_tokens.parse_scopes(raw) == expected


@pytest.mark.parametrize("raw", ["", "admin", "read,write", "run:external", "read,run:external"])
def test_parse_scopes_rejects(raw):
    with pytest.raises(ValueError):
        api_tokens.parse_scopes(raw)


def test_create_stores_only_the_hash(db_session, user):
    row, plain = api_tokens.create(db_session, user, " laptop ", "read,run", expires_days=7)
    assert row.name == "laptop"
    assert row.token_hash == api_tokens.hash_token(plain)
    assert plain not in json.dumps(api_tokens.public_view(row), default=str)
    assert api_tokens.token_scopes(row) == ["read", "run"]
    assert api_tokens.has_scope(row, "run") and not api_tokens.may_submit(row)
    granted, _ = api_tokens.create(db_session, user, "submit", "read,run,run:external")
    assert api_tokens.may_submit(granted)


def test_create_validates(db_session, user):
    with pytest.raises(ValueError):
        api_tokens.create(db_session, user, "  ", "read")
    with pytest.raises(ValueError):
        api_tokens.create(db_session, user, "x", "read", expires_days=0)


def test_lookup(db_session, user):
    row, plain = api_tokens.create(db_session, user, "t", "read")
    assert api_tokens.lookup(db_session, plain).id == row.id
    assert api_tokens.lookup(db_session, "aas_wrong") is None
    assert api_tokens.lookup(db_session, plain[4:]) is None  # wrong prefix
    assert api_tokens.lookup(db_session, "") is None


def test_lookup_rejects_revoked_and_expired(db_session, user):
    _, revoked = api_tokens.create(db_session, user, "r", "read")
    _, expired = api_tokens.create(db_session, user, "e", "read")
    for tok in db_session.exec(ApiToken.__table__.select()).all():
        row = db_session.get(ApiToken, tok.id)
        if row.name == "r":
            row.revoked_at = datetime.now(UTC)
        else:
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db_session.add(row)
    db_session.commit()
    assert api_tokens.lookup(db_session, revoked) is None
    assert api_tokens.lookup(db_session, expired) is None


def test_touch_is_throttled(db_session, user):
    row, _ = api_tokens.create(db_session, user, "t", "read")
    api_tokens.touch(db_session, row)
    first = row.last_used_at
    assert first is not None
    api_tokens.touch(db_session, row)
    assert row.last_used_at == first


def test_corrupt_scopes_mean_no_scopes():
    assert api_tokens.token_scopes(ApiToken(user_id=1, name="x", token_hash="h",
                                            prefix="p", scopes="not json")) == []
