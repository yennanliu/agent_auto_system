"""Applications read model: one row per job per channel (issue #208, phase 1).

Every apply run already reports what happened to each job in its result
(``applied`` / ``skipped`` / ``manual`` / ``external`` / ``drafted`` lists), and
every site keeps an "already applied" ledger file. This module folds both into
the ``application`` table so there is one place to ask "what did I apply to, and
what still needs me?".

It is a **read model**. The ledger files remain the only thing an apply tool
checks before submitting; nothing here decides whether to apply, and a failure
here never fails a run.

Rules:

* A job is identified by the site's own id (``ext_ref``: a result's ``job_id``,
  the last part of a ledger key), so a ledger entry and the run that wrote it
  are one row. Without an id, by ``posting_key``.
* ``posting_key`` — normalised company + title — is the same for a posting on
  every channel; that is what ``cross_channel`` groups on.
* A row only moves forward: ``applied`` is never overwritten by a later skip or
  dry run (``_RANK``).
* Ordinary skips (wrong keywords, already applied, not relevant) are not stored;
  a skip is kept only when it needs the candidate — an unanswered required
  question (``needs_answer``) or a failure.
"""
import json
import logging
import os
import re
from datetime import UTC, datetime

from sqlalchemy import func
from sqlmodel import Session, select

from src.jobapply.core import sites
from src.jobapply.core.ledger import load_ledger
from src.jobapply.core.rules import clean_company_name
from src.models import Application, Job, Run

logger = logging.getLogger(__name__)

STATUSES = ("applied", "pending", "drafted", "manual", "needs_answer", "failed", "dry_run",
            "not_received")
# Statuses that still need the candidate to do something.
ATTENTION = ("pending", "manual", "needs_answer", "failed")
_RANK = {"applied": 6, "pending": 5, "drafted": 5, "manual": 4, "needs_answer": 3,
         "failed": 2, "dry_run": 1, "not_received": 0}
# Set only by ``settle``: the site itself was asked and has no application. It is
# a finding, not a step forward, so it replaces "pending" and holds against
# evidence older than the check — a replayed run that saw "unconfirmed" must not
# bring the question back.
SETTLED = ("not_received",)

# A tool's own status word → ours. Anything else falls back to the list it was in.
_STATUS = {
    "applied": "applied", "submitted": "applied",
    "pending": "pending", "unconfirmed": "pending", "needs_verification": "pending",
    "manual": "manual", "external": "manual", "needs_account": "manual",
    "failed": "failed", "blocked": "failed", "session_expired": "failed",
    "prepared": "dry_run", "drafted": "drafted",
}
_LIST_STATUS = {"applied": "applied", "pending": "pending", "manual": "manual",
                "external": "manual", "drafted": "drafted"}
_DATED = ("applied", "pending", "drafted")

# (channel, env var naming the ledger, default path) — from the site registry.
LEDGERS = tuple((s.job_type, s.ledger_env, s.ledger_default) for s in sites.SITES if s.ledger_default)
# A ledger keeps no URL, but for these sites the key spells one.
_LEDGER_URL = {
    "tw104_apply": re.compile(r"^(?P<id>[A-Za-z0-9]+)$"),
    "greenhouse_apply": re.compile(r"^(?P<board>[A-Za-z0-9_-]+)/(?P<id>\d+)$"),
}
_LEDGER_URL_FORMAT = {
    "tw104_apply": "https://www.104.com.tw/job/{id}",
    "greenhouse_apply": "https://job-boards.greenhouse.io/{board}/jobs/{id}",
}
# A ledger other channels write too: ats_apply's Greenhouse adapter records in
# the Greenhouse ledger. Such an entry belongs to the row that channel already has.
SHARED_LEDGERS = {"greenhouse_apply": ("ats_apply",)}


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").casefold()).strip()


def posting_key(company: str, title: str, fallback: str = "") -> str:
    """Normalised "company|title". With no company (freelance projects), the
    ``fallback`` (url or site id) keeps two same-titled projects apart."""
    co = _norm(clean_company_name(company or "")) or _norm(company)
    return f"{co or _norm(fallback)}|{_norm(title)}"[:400]


_TOKEN = re.compile(r"[A-Za-z0-9_-]{4,}")


def _ledger_ref(key: str) -> str:
    """The job's own id inside a ledger key: "workday:acme.wd1/Search/Dev_R1" →
    "Dev_R1", "appier/4869920" → "4869920", "8yecp" → "8yecp". The same id is
    part of the job's URL, which is how a ledger row finds its run row."""
    return re.split(r"[/:]", key)[-1][:200]


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


def _text(value, limit: int = 500) -> str:
    return str(value or "").strip()[:limit]


def _entry(item: dict, list_name: str, dry_run: bool) -> dict | None:
    if not isinstance(item, dict) or not _text(item.get("title")):
        return None
    word = str(item.get("status") or "").lower()
    status = _STATUS.get(word) or _LIST_STATUS.get(list_name)
    unanswered = item.get("unanswered")
    if list_name == "skipped" and status not in ("pending", "failed", "manual"):
        if not unanswered:
            return None  # an ordinary skip: nothing for the candidate to do
        status = "needs_answer"
    if status is None:
        return None
    if status == "applied" and (dry_run or item.get("submitted") is False):
        status = "dry_run"
    reason = _text(item.get("reason"))
    if status == "needs_answer" and isinstance(unanswered, list):
        reason = _text("; ".join(str(u) for u in unanswered))
    url = _text(item.get("apply_url") or item.get("url"), 1000)
    return {
        "posting_key": posting_key(item.get("company", ""), item["title"],
                                   url or str(item.get("job_id") or item.get("id") or "")),
        "company": _text(item.get("company"), 200), "title": _text(item["title"], 300),
        "location": _text(item.get("location"), 200), "url": url,
        "ext_ref": _text(item.get("job_id") or item.get("case_id") or item.get("id"), 200),
        "status": status, "reason": "" if status == "applied" else reason,
        "applied_at": _when(item.get("applied_at")),
    }


def entries_from_result(result: dict) -> list[dict]:
    """The rows one run result yields — pure. One per posting, best status wins
    (a ``pending`` job is listed under both ``pending`` and ``skipped``)."""
    if not isinstance(result, dict):
        return []
    dry_run = bool(result.get("dry_run")) or result.get("submit_bids") is False
    best: dict[str, dict] = {}
    for list_name in ("applied", "pending", "drafted", "manual", "external", "skipped"):
        items = result.get(list_name)
        for item in items if isinstance(items, list) else []:
            entry = _entry(item, list_name, dry_run)
            if entry is None:
                continue
            ident = entry["ext_ref"] or entry["posting_key"]
            seen = best.get(ident)
            if seen is None or _RANK[entry["status"]] > _RANK[seen["status"]]:
                best[ident] = entry
    return list(best.values())


def _ledger_url(channel: str, key: str) -> str:
    m = _LEDGER_URL[channel].match(key) if channel in _LEDGER_URL else None
    return _LEDGER_URL_FORMAT[channel].format(**m.groupdict()) if m else ""


def entries_from_ledger(ledger: dict, channel: str = "") -> list[dict]:
    """The rows a ledger file yields — pure. Live claims are skipped."""
    out = []
    for key, job in ledger.items():
        if not isinstance(job, dict) or not _text(job.get("title")):
            continue
        status = _STATUS.get(str(job.get("status") or "applied").lower())
        if status not in _DATED:
            continue  # "claimed": a run is mid-form
        out.append({
            "posting_key": posting_key(job.get("company", ""), job["title"], str(key)),
            "company": _text(job.get("company"), 200), "title": _text(job["title"], 300),
            "location": "", "url": _ledger_url(channel, str(key)),
            "ext_ref": _ledger_ref(str(key)), "status": status,
            "reason": "" if status != "pending" else "Submit was clicked but never confirmed",
            "applied_at": _when(job.get("applied_at") or job.get("drafted_at")),
        })
    return out


def _unique(pairs) -> dict:
    """key → row for keys that name exactly one row (an ambiguous key matches nothing)."""
    out: dict = {}
    for key, row in pairs:
        out[key] = None if key in out and out[key] is not row else row
    return {k: v for k, v in out.items() if v is not None}


def _find(e: dict, by_key: dict, by_ref: dict, by_url_token: dict) -> Application | None:
    """The stored row for an entry: the same site job id (also a ledger id found
    inside a stored URL, or a stored id found inside this entry's URL), else the
    same posting when the two do not carry different ids."""
    ref = e["ext_ref"]
    row = (by_ref.get(ref) or by_url_token.get(ref)) if ref else None
    if row is None and e["url"]:
        row = next((by_ref[t] for t in _TOKEN.findall(e["url"]) if t in by_ref), None)
    if row is None:
        row = by_key.get(e["posting_key"])
        if row is not None and ref and row.ext_ref and row.ext_ref != ref:
            return None  # same company and title, another opening
    return row


def _merge(session: Session, channel: str, entries: list[dict], *, insert: bool,
           run_id: int | None = None, user_id: int | None = None,
           seen_at: datetime | None = None) -> tuple[int, list[dict]]:
    """Move stored rows forward and (``insert``) add the rest.
    Returns (rows changed, entries that matched no stored row)."""
    if not entries:
        return 0, []
    now = seen_at or datetime.now(UTC).replace(tzinfo=None)
    rows = session.exec(select(Application).where(Application.channel == channel)).all()
    by_key = {r.posting_key: r for r in rows}
    by_ref = _unique((r.ext_ref, r) for r in rows if r.ext_ref)
    by_url_token = _unique((t, r) for r in rows if r.url for t in set(_TOKEN.findall(r.url)))
    changed, unmatched = 0, []
    for e in entries:
        row = _find(e, by_key, by_ref, by_url_token)
        dated = (e["applied_at"] or now) if e["status"] in _DATED else None
        if row is None:
            unmatched.append(e)
            if not insert:
                continue
            row = Application(channel=channel, run_id=run_id, user_id=user_id,
                              first_seen_at=dated or now, updated_at=dated or now,
                              **{**e, "applied_at": dated})
            by_key[e["posting_key"]] = row
            if e["ext_ref"]:
                by_ref.setdefault(e["ext_ref"], row)
        else:
            filled = False
            # A ledger row without a company was keyed on its site id; adopt the
            # real key once a run names the company, so channels line up.
            if e["company"] and not row.company:
                by_key.setdefault(e["posting_key"], row)
                row.posting_key, filled = e["posting_key"], True
            # Fill gaps a ledger import left (it knows no url or location).
            for col in ("url", "location", "company", "ext_ref"):
                if e[col] and not getattr(row, col):
                    setattr(row, col, e[col])
                    filled = True
            if row.user_id is None and user_id is not None:
                row.user_id, filled = user_id, True
            stale = row.status in SETTLED and (dated or now) <= row.updated_at
            if _RANK[e["status"]] > _RANK.get(row.status, 0) and not stale:
                row.status, row.reason = e["status"], e["reason"]
                row.applied_at = dated or row.applied_at
                row.run_id = run_id if run_id is not None else row.run_id
                row.updated_at = dated or now  # a ledger import carries its own date
            elif not filled:
                continue
        session.add(row)
        changed += 1
    return changed, unmatched


def upsert(session: Session, channel: str, entries: list[dict], *, run_id: int | None = None,
           user_id: int | None = None, seen_at: datetime | None = None) -> int:
    """Insert new rows and move existing ones forward. Returns rows changed.
    The caller commits."""
    return _merge(session, channel, entries, insert=True, run_id=run_id, user_id=user_id,
                  seen_at=seen_at)[0]


def settle(session: Session, channel: str, ext_refs, reason: str) -> int:
    """Record that the site was asked about these unconfirmed submissions and has
    none of them: ``pending`` rows become ``not_received``. Returns rows changed.
    The caller commits."""
    refs = {str(r) for r in ext_refs}
    if not refs:
        return 0
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = session.exec(select(Application).where(
        Application.channel == channel, Application.status == "pending",
        Application.ext_ref.in_(refs))).all()
    for row in rows:
        row.status, row.reason, row.updated_at = "not_received", reason[:500], now
        session.add(row)
    return len(rows)


def _engine():
    from src.database import get_engine
    return get_engine()


def record_result(job_type: str, run_id: int, result: dict) -> None:
    """``AutomationSpec.result_hook`` for the apply types: fold one finished
    run's result into the table. Never raises."""
    try:
        entries = entries_from_result(result)
        if not entries:
            return
        with Session(_engine()) as s:
            run = s.get(Run, run_id)
            upsert(s, job_type, entries, run_id=run_id, user_id=run.user_id if run else None)
            s.commit()
    except Exception:  # noqa: BLE001 — tracking must never break a run
        logger.exception("application tracking failed for run %s", run_id)


def tracked_job_types() -> set[str]:
    from src.automation import spec
    return {jt for jt, s in spec.REGISTRY.items() if s.result_hook == spec._TRACK_APPLICATIONS}


def sync(session: Session | None = None) -> dict:
    """Rebuild from history: every stored run result (oldest first), then the
    ledger files. Idempotent — run it as often as you like."""
    own = session is None
    session = session or Session(_engine())
    counts = {"runs": 0, "from_runs": 0, "from_ledgers": 0}
    try:
        types = tracked_job_types()
        rows = session.exec(select(Run, Job.job_type).join(Job, Run.job_id == Job.id)
                            .where(Job.job_type.in_(types), Run.result.is_not(None))
                            .order_by(Run.id)).all()
        for run, job_type in rows:
            try:
                result = json.loads(run.result)
            except (TypeError, ValueError):
                continue
            counts["runs"] += 1
            counts["from_runs"] += upsert(session, job_type, entries_from_result(result),
                                          run_id=run.id, user_id=run.user_id,
                                          seen_at=run.finished_at or run.started_at)
        for channel, env, default in LEDGERS:
            entries = entries_from_ledger(load_ledger(os.getenv(env, default)), channel)
            for other in SHARED_LEDGERS.get(channel, ()):
                changed, entries = _merge(session, other, entries, insert=False)
                counts["from_ledgers"] += changed
            counts["from_ledgers"] += upsert(session, channel, entries)
        session.commit()
    finally:
        if own:
            session.close()
    return counts


def cross_channel(session: Session, user_id: int | None = None) -> set[str]:
    """Posting keys that appear on more than one channel."""
    stmt = (select(Application.posting_key).group_by(Application.posting_key)
            .having(func.count(func.distinct(Application.channel)) > 1))
    if user_id is not None:
        stmt = stmt.where(Application.user_id == user_id)
    return set(session.exec(stmt).all())


if __name__ == "__main__":  # uv run python -m src.jobapply.tracker
    from src.database import init_db
    init_db()
    print(json.dumps(sync()))
