"""Workday tenant accounts: where the per-tenant login is stored (env, settings, keychain,
the git-ignored accounts file) and how a password is found or generated.
"""
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from datetime import UTC, datetime


def split_token(token: str) -> tuple[str, str, str]:
    """``"ngc.wd1/Site"`` → ``("ngc", "wd1", "Site")``."""
    host, _, site = token.partition("/")
    tenant, _, wd = host.rpartition(".")
    if not (tenant and wd and site):
        raise ValueError(f"not a Workday board token: {token!r} (want <tenant>.<wdN>/<site>)")
    return tenant, wd, site


# ── credentials ──────────────────────────────────────────────────────────────

KEYCHAIN_SERVICE = "agent-auto-system workday {host}"


def host_of(token: str) -> str:
    """``"3m.wd1/Search"`` → ``"3m.wd1"`` (one account per tenant)."""
    tenant, wd, _ = split_token(token)
    return f"{tenant}.{wd}".lower()


def env_name(host: str) -> str:
    return "WORKDAY_PASSWORD_" + re.sub(r"[^A-Z0-9]+", "_", host.upper())


# Accounts the automation created (or the user added): e-mail + password per
# tenant. Under data/, which is git-ignored; written 0600. NEVER commit it.
DEFAULT_ACCOUNTS_PATH = "data/workday_accounts.json"


def accounts_path() -> str:
    return os.getenv("WORKDAY_ACCOUNTS_FILE", DEFAULT_ACCOUNTS_PATH)


def load_accounts(path: str | None = None) -> dict:
    """``{host: {email: {"password", "created_at", "status"}}}``."""
    try:
        with open(path or accounts_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_accounts(data: dict, path: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".workday_accounts_", suffix=".json", dir=folder)
    try:
        os.chmod(tmp, 0o600)  # owner only, before a single secret is written
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def save_account(host: str, email: str, password: str, status: str = "creating",
                 path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    data.setdefault(host, {})[email.lower()] = {
        "password": password, "status": status,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds")}
    _write_accounts(data, path)


def mark_account(host: str, email: str, status: str, path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    entry = data.get(host, {}).get(email.lower())
    if entry is not None:
        entry["status"] = status
        _write_accounts(data, path)


def forget_account(host: str, email: str, path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    if data.get(host, {}).pop(email.lower(), None) is not None:
        _write_accounts(data, path)


def generate_password(length: int = 20) -> str:
    """Meets Workday's rules (upper, lower, digit, special, 8+), unique per tenant."""
    pools = ("ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789", "!@#$%*-_=+?")
    chars = [secrets.choice(p) for p in pools]
    chars += [secrets.choice("".join(pools)) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def password_for(host: str, email: str = "") -> str | None:
    """A tenant's password: env var, the encrypted settings store, the local
    accounts file, then (macOS) the Keychain under ``KEYCHAIN_SERVICE``."""
    if os.getenv(env_name(host)):
        return os.environ[env_name(host)]
    try:
        from src.settings_store import get_workday_password
        stored = get_workday_password(host)
        if stored:
            return stored
    except Exception:  # noqa: BLE001 — no DB here: try the file / Keychain
        pass
    if email:
        local = load_accounts().get(host, {}).get(email.lower()) or {}
        if local.get("password") and local.get("status") != "create_failed":
            return local["password"]
    if sys.platform == "darwin" and email:
        try:
            out = subprocess.run(["security", "find-generic-password", "-s",
                                  KEYCHAIN_SERVICE.format(host=host), "-a", email, "-w"],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:  # noqa: BLE001
            pass
    return None
