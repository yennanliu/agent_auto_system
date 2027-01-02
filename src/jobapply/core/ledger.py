"""The local "already applied" ledger: a JSON file per site, written under a thread lock
plus an flock, with claims so two runs never submit the same job.
"""
import contextlib
import json
import os
import threading
import uuid
from datetime import UTC, datetime

try:  # POSIX advisory file lock; the ledger is still thread-safe without it
    import fcntl
except ImportError:  # pragma: no cover — Windows
    fcntl = None




# ── local ledger (no site-side "already applied" without a login) ────────────

def load_ledger(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def applied_companies(*ledgers: dict) -> set[str]:
    """Lower-cased names of the companies these ledgers show an application to.
    An entry from before ledgers had a ``status`` is an application; a bare
    claim (a run that is still filling the form) is not."""
    return {e["company"].lower() for ledger in ledgers for e in ledger.values()
            if isinstance(e, dict) and e.get("company")
            and e.get("status", "applied") in ("applied", "pending")}


# Several runs may apply at once — runs of one automation (per-type queue > 1 in
# src/config/concurrency.yaml), other automations sharing a ledger, or other
# processes (scripts, extra workers). Every read-modify-write happens under
# _LEDGER_LOCK (threads) plus an flock on "<ledger>.lock" (processes), and the
# file is replaced atomically. Claims live IN the ledger file, so every process
# sees them:
#   "claimed" — a run is filling this job's form (not yet Submitted)
#   "pending" — Submit is about to be / was clicked, never confirmed: the
#               employer may have it, so it is never resent automatically
#   "applied" — confirmed
_LEDGER_LOCK = threading.RLock()


CLAIM_TTL_SECS = 30 * 60  # a "claimed" entry older than this was left by a crashed run


@contextlib.contextmanager
def _locked(path: str):
    with _LEDGER_LOCK:
        if fcntl is None:
            yield
            return
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _write_ledger(path: str, ledger: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def record_applied(path: str, key: str, job: dict, status: str = "applied") -> None:
    """Add ``key`` (the adapter's canonical job id) to the ledger at ``path``.
    ``status`` is "applied" (confirmed) or "pending" (Submit was clicked but no
    confirmation was seen — the employer may have it, so it must not be sent
    again automatically). The file is re-read under the lock and replaced
    atomically, so no concurrent run's entry is lost."""
    with _locked(path):
        ledger = load_ledger(path)
        ledger[key] = {
            "title": job.get("title", ""), "company": job.get("company", ""),
            "applied_at": _now(), "status": status,
        }
        _write_ledger(path, ledger)


def _claim_is_live(entry) -> bool:
    try:
        at = datetime.fromisoformat(entry["claimed_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return (datetime.now(UTC) - at).total_seconds() < CLAIM_TTL_SECS


def ledger_entry_blocks(entry) -> bool:
    """Does a ledger entry stop another apply attempt? Anything but a stale claim."""
    if not isinstance(entry, dict) or entry.get("status") != "claimed":
        return True  # applied / pending / legacy (non-dict) entries
    return _claim_is_live(entry)


class LedgerClaim:
    """A reservation of one job in the ledger file (see ``ledger_claim``).
    Falsy when the job was already taken."""

    def __init__(self, path: str, key: str, job: dict, token: str | None):
        self.path, self.key, self.job, self.token = path, key, job, token

    def __bool__(self) -> bool:
        return self.token is not None

    def _entry(self, status: str) -> dict:
        return {"title": self.job.get("title", ""), "company": self.job.get("company", ""),
                "applied_at": _now(), "status": status, "token": self.token}

    def submitting(self) -> bool:
        """Call immediately BEFORE clicking Submit. Returns True (and marks the
        job "pending" on disk, so an exception, a killed server or a crash after
        the click can never lead to an automatic resend) only while this claim
        still owns the job — a run stalled past ``CLAIM_TTL_SECS`` may have lost
        it to another run. On False the caller must NOT click Submit."""
        with _locked(self.path):
            ledger = load_ledger(self.path)
            entry = ledger.get(self.key)
            if not (isinstance(entry, dict) and entry.get("token") == self.token
                    and entry.get("status") in ("claimed", "pending")):
                return False
            ledger[self.key] = self._entry("pending")
            _write_ledger(self.path, ledger)
            return True

    def confirmed(self) -> None:
        """The site confirmed the application — record it as "applied"."""
        with _locked(self.path):
            ledger = load_ledger(self.path)
            ledger[self.key] = self._entry("applied")
            _write_ledger(self.path, ledger)

    def _release(self) -> None:
        """Drop our claim if Submit was never reached (status still "claimed")."""
        with _locked(self.path):
            ledger = load_ledger(self.path)
            entry = ledger.get(self.key)
            if isinstance(entry, dict) and entry.get("status") == "claimed" \
                    and entry.get("token") == self.token:
                del ledger[self.key]
                _write_ledger(self.path, ledger)


class _DryRunClaim:
    """Stand-in claim for a dry run: nothing is submitted, so nothing is
    reserved — a dry run must never make a concurrent real run skip a job."""

    def __bool__(self) -> bool:
        return True

    def submitting(self) -> bool:
        return True

    def confirmed(self) -> None:
        pass


@contextlib.contextmanager
def ledger_claim(path: str, key: str, job: dict | None = None, dry_run: bool = False):
    """Reserve ``key`` in the ledger file for one apply attempt. Yields a falsy
    claim when the job is applied, pending, or claimed by another live run (in
    any process) — skip it then. Call ``claim.submitting()`` right before the
    Submit click and ``claim.confirmed()`` on confirmation; on exit a claim that
    never reached Submit is removed (the job may be retried), while a
    "pending" one stays — even when the body raised. With ``dry_run`` the
    ledger is not touched at all (a truthy no-op claim is yielded)."""
    if dry_run:
        yield _DryRunClaim()
        return
    job = job or {}
    with _locked(path):
        ledger = load_ledger(path)
        if key in ledger and ledger_entry_blocks(ledger[key]):
            token = None
        else:
            token = uuid.uuid4().hex
            ledger[key] = {"title": job.get("title", ""), "company": job.get("company", ""),
                           "status": "claimed", "claimed_at": _now(),
                           "token": token, "pid": os.getpid()}
            _write_ledger(path, ledger)
    claim = LedgerClaim(path, key, job, token)
    try:
        yield claim
    finally:
        if claim:
            claim._release()
