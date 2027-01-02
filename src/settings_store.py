"""Runtime-configurable settings backed by the ``Setting`` table.

Two things admins configure at runtime live here:

* **LLM API keys** — stored encrypted (Fernet, key derived from ``APP_SECRET``).
  ``get_llm_key`` prefers the DB value, falling back to the environment variable,
  so existing ``.env`` keys keep working untouched.
* **Enabled automations** — which job types may be run system-wide. Unset means
  "all enabled", so upgrades don't disable anything.
"""

import base64
import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from src.app_secret import get_app_secret
from src.automation.spec import job_types as _job_types
from src.database import get_engine
from src.models import Setting

logger = logging.getLogger(__name__)

# Canonical automation job types — the allowlist that gates both UI visibility
# and server-side running. Derived from the automation registry (SSOT) so it can
# never drift from the dispatch/validator/rubric tables. See src/automation/spec.py.
ALL_AUTOMATIONS = _job_types()

_ENABLED_KEY = "enabled_automations"
_LLM_KEY_PREFIX = "llm_key:"
_EVAL_JUDGE_KEY = "eval_judge"
_COVER_LETTERS_KEY = "tw104_cover_letters"
_RESUME_TAILOR_KEY = "resume_tailor"

_COVER_LETTER_MAX = 2000   # matches 104's own 自我推薦信 limit
_COVER_LETTERS_MAX_COUNT = 50


# ── Generic key/value access ──────────────────────────────────────────────────

def get_setting(key: str) -> str | None:
    # Resilient to a missing table / unconfigured DB (e.g. the harness used
    # outside the web app): callers fall back to environment defaults.
    try:
        with Session(get_engine()) as s:
            row = s.get(Setting, key)
            return row.value if row else None
    except SQLAlchemyError:
        logger.debug("Setting table unavailable while reading %r; treating as unset", key)
        return None


def set_setting(key: str, value: str) -> None:
    with Session(get_engine()) as s:
        row = s.get(Setting, key)
        if row:
            row.value = value
            row.updated_at = datetime.now(UTC)
        else:
            row = Setting(key=key, value=value)
        s.add(row)
        s.commit()


def delete_setting(key: str) -> None:
    with Session(get_engine()) as s:
        row = s.get(Setting, key)
        if row:
            s.delete(row)
            s.commit()


# ── Encryption ────────────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    # APP_SECRET is static for the process lifetime, so derive the key once.
    key = base64.urlsafe_b64encode(hashlib.sha256(get_app_secret().encode()).digest())
    return Fernet(key)


def _encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def _decrypt(token: str) -> str | None:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        # Wrong/rotated APP_SECRET, or a non-token value — treat as unset.
        return None


# ── Workday candidate-account passwords (one per employer tenant) ─────────────

def _workday_key(host: str) -> str:
    return f"workday_password:{host.strip().lower()}"


def get_workday_password(host: str) -> str | None:
    """The stored password for a Workday tenant (``"3m.wd1"``), or None."""
    token = get_setting(_workday_key(host))
    return _decrypt(token) if token else None


def set_workday_password(host: str, plaintext: str) -> None:
    set_setting(_workday_key(host), _encrypt(plaintext))


def clear_workday_password(host: str) -> None:
    delete_setting(_workday_key(host))


# ── LLM API keys ──────────────────────────────────────────────────────────────

def get_llm_key(provider: str, env_name: str) -> str | None:
    """Resolve a provider's API key: DB (decrypted) first, then environment."""
    stored = get_setting(_LLM_KEY_PREFIX + provider)
    if stored:
        decrypted = _decrypt(stored)
        if decrypted:
            return decrypted
    return os.getenv(env_name)


def set_llm_key(provider: str, plaintext: str) -> None:
    set_setting(_LLM_KEY_PREFIX + provider, _encrypt(plaintext))


def clear_llm_key(provider: str) -> None:
    """Remove the DB override; resolution falls back to the environment."""
    delete_setting(_LLM_KEY_PREFIX + provider)


def llm_key_status(provider: str, env_name: str) -> dict:
    """Where the key comes from and a masked preview — never the plaintext."""
    stored = get_setting(_LLM_KEY_PREFIX + provider)
    if stored and (decrypted := _decrypt(stored)):
        return {"configured": True, "source": "db", "masked": _mask(decrypted)}
    env_val = os.getenv(env_name)
    if env_val:
        return {"configured": True, "source": "env", "masked": _mask(env_val)}
    return {"configured": False, "source": None, "masked": None}


def _mask(value: str) -> str:
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}…{value[-4:]}"


# ── Enabled automations ───────────────────────────────────────────────────────

def get_enabled_automations() -> list[str]:
    """The set of enabled job types. Unset → all enabled (safe upgrade default)."""
    raw = get_setting(_ENABLED_KEY)
    if raw is None:
        return list(ALL_AUTOMATIONS)
    try:
        stored = json.loads(raw)
    except (ValueError, TypeError):
        return list(ALL_AUTOMATIONS)
    # Only return job types we still know about.
    return [t for t in stored if t in ALL_AUTOMATIONS]


def set_enabled_automations(job_types: list[str]) -> None:
    cleaned = [t for t in job_types if t in ALL_AUTOMATIONS]
    set_setting(_ENABLED_KEY, json.dumps(cleaned))


def is_automation_enabled(job_type: str) -> bool:
    if job_type in get_enabled_automations():
        return True
    # Admin-authored custom automations (custom:<slug>) are gated by their own
    # enabled flag, not the built-in allowlist. See src/custom_automations.py.
    if job_type.startswith("custom:"):
        from src import custom_automations
        return custom_automations.is_enabled(job_type)
    return False


# ── Evaluation judge (LLM-as-judge model) ─────────────────────────────────────

def get_eval_judge() -> tuple[str | None, str | None]:
    """Admin-configured judge as (provider, model). ``(None, None)`` means unset —
    the evaluator then uses its env override or code default. A provider with a
    ``None`` model means "that provider's default model"."""
    raw = get_setting(_EVAL_JUDGE_KEY)
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
        return (data.get("provider") or None), (data.get("model") or None)
    except (ValueError, TypeError):
        return None, None


def set_eval_judge(provider: str | None, model: str | None) -> None:
    """Set (or, with a falsy provider, clear → revert to env/default) the judge."""
    if not provider:
        delete_setting(_EVAL_JUDGE_KEY)
        return
    set_setting(_EVAL_JUDGE_KEY, json.dumps({"provider": provider, "model": model or None}))


# ── Résumé tailoring, per automation ──────────────────────────────────────────

def get_resume_tailor() -> dict[str, bool]:
    """Every tailoring switch with its effective value. A type is off until an admin
    turns it on; a part (one ATS platform) is on, so it follows its type."""
    from src.automation import spec
    try:
        stored = json.loads(get_setting(_RESUME_TAILOR_KEY) or "{}")
    except (ValueError, TypeError):
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    return {t["key"]: bool(stored.get(t["key"], bool(t["part"])))
            for t in spec.resume_tailor_targets()}


def set_resume_tailor(values: dict[str, bool]) -> None:
    """Change the switches named in ``values``; the rest keep theirs."""
    current = get_resume_tailor()
    unknown = sorted(set(values) - set(current))
    if unknown:
        raise ValueError(f"unknown résumé-tailoring switch: {', '.join(unknown)}")
    set_setting(_RESUME_TAILOR_KEY, json.dumps({**current, **{k: bool(v) for k, v in values.items()}}))


def resume_tailor_on(job_type: str, part: str = "") -> bool:
    """The switch for a type, or for one part of it (regardless of the type's own)."""
    return get_resume_tailor().get(f"{job_type}:{part}" if part else job_type, False)


def with_tailor_defaults(entries: list[dict]) -> list[dict]:
    """Manifest entries with the switches applied: ``tailor_default`` on the types that
    tailor, and the same value as their ``tailor_resume`` field's default."""
    switches = get_resume_tailor()
    for e in entries:
        if e["job_type"] in switches:
            e["tailor_default"] = switches[e["job_type"]]
            for f in e["fields"]:
                if f["name"] == "tailor_resume":
                    f["default"] = e["tailor_default"]
    return entries


# ── 104 cover-letter (自我推薦信) patterns ─────────────────────────────────────
# Named, reusable 自我推薦信 templates for the tw104_apply automation. Stored
# globally as a JSON list [{"name", "text"}] so they persist across runs and can
# be picked in the UI. Kept small and plain (no encryption) — this is user
# content, not a secret.

def get_cover_letters() -> list[dict]:
    """All saved cover-letter patterns as [{"name", "text"}], newest-first order
    preserved. Returns [] when unset or unreadable."""
    raw = get_setting(_COVER_LETTERS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict) and item.get("name"):
            out.append({"name": str(item["name"]), "text": str(item.get("text") or "")})
    return out


def save_cover_letter(name: str, text: str) -> list[dict]:
    """Upsert a pattern by name (case-sensitive). Text is trimmed to the site
    limit; the name to 60 chars. Returns the updated list. Raises ValueError on
    an empty name."""
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("cover letter name is required")
    text = (text or "")[:_COVER_LETTER_MAX]
    letters = [c for c in get_cover_letters() if c["name"] != name]
    letters.insert(0, {"name": name, "text": text})
    del letters[_COVER_LETTERS_MAX_COUNT:]
    set_setting(_COVER_LETTERS_KEY, json.dumps(letters, ensure_ascii=False))
    return letters


def delete_cover_letter(name: str) -> list[dict]:
    """Remove a pattern by name. Returns the updated list."""
    name = (name or "").strip()
    letters = [c for c in get_cover_letters() if c["name"] != name]
    set_setting(_COVER_LETTERS_KEY, json.dumps(letters, ensure_ascii=False))
    return letters
