"""Settle 104 applications the ledger holds as "pending".

A pending entry means 確認送出 was clicked but the run never saw
``/job/apply/done/``: 104 may or may not have the application, so no run sends
it again. 104 itself knows: the job page's apply button reads 已應徵 once an
application exists. This opens each pending job's page — read-only, never a
click — and sorts it into:

  * ``applied``      the button reads 已應徵
  * ``not_applied``  the button still offers 應徵: the submission never arrived
  * ``closed``       no apply button (job taken down): cannot be told any more
  * ``blocked``      104 answered with its bot check; the pass stops there

``write=True`` turns the ``applied`` ones into confirmed ledger entries, keeping
their original date. ``not_applied`` entries are only reported: releasing one
lets a later run apply again, which is the user's call (``release=True``).
"""
import os
from collections.abc import Callable

from src.automation.browser_session import session_state_path
from src.jobapply.core import ledger as ledger_file
from src.jobapply.tools import tw104_apply_tool as tool
from src.jobapply.tools import tw104_pacing as pacing
from src.jobapply.tools.ats_common import first_visible, load_ledger, noop

_SESSION_CHECK_URL = "https://www.104.com.tw/jobs/search/?keyword=engineer"


def pending_ids(ledger: dict) -> list[str]:
    return [k for k, v in ledger.items() if isinstance(v, dict) and v.get("status") == "pending"]


def read_state(page, job_id: str, log: Callable = noop) -> str:
    """What 104's job page says about our application: see the module docstring."""
    pacing.pace(log)
    page.goto(f"https://www.104.com.tw/job/{job_id}", wait_until="domcontentloaded", timeout=30000)
    try:
        page.wait_for_selector(", ".join(tool._APPLY_BTN_SELECTORS), timeout=12000)
    except Exception:  # noqa: BLE001 — a closed job never renders one
        pass
    button = first_visible(page, tool._APPLY_BTN_SELECTORS)
    if button is None:
        return "blocked" if tool._bot_challenged(page) else "closed"
    try:
        text = button.inner_text(timeout=2000) or ""
    except Exception:  # noqa: BLE001
        return "closed"
    return "applied" if "已應徵" in text else "not_applied"


def settle(path: str, states: dict[str, str], *, release: bool = False) -> dict:
    """Write what was learned into the ledger at ``path``, under its lock. Only an
    entry that is still "pending" is touched, so a concurrent run's change wins."""
    confirmed = released = 0
    with ledger_file._locked(path):
        ledger = load_ledger(path)
        for job_id, state in states.items():
            entry = ledger.get(job_id)
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                continue
            if state == "applied":
                ledger[job_id] = {**entry, "status": "applied", "confirmed_by": "reconcile"}
                confirmed += 1
            elif state == "not_applied" and release:
                del ledger[job_id]
                released += 1
        if confirmed or released:
            ledger_file._write_ledger(path, ledger)
    return {"confirmed": confirmed, "released": released}


def reconcile(*, write: bool = False, release: bool = False, limit: int = 0,
              ledger_path: str | None = None, state_path: str | None = None,
              log: Callable[[str], None] = noop) -> dict:
    """Read every pending job's page once. Returns the per-job ``states``, their
    ``counts`` and, with ``write``, what ``settle`` changed. Never raises for one
    bad page; stops at the first bot check rather than push through it."""
    from playwright.sync_api import sync_playwright

    ledger_path = ledger_path or os.getenv("TW104_LEDGER", tool.DEFAULT_LEDGER_PATH)
    state_path = state_path or session_state_path("tw104")
    ids = pending_ids(load_ledger(ledger_path))
    if limit:
        ids = ids[:limit]
    out = {"pending": len(ids), "states": {}, "counts": {}, "stopped": ""}
    if not ids:
        return out
    if not (state_path and os.path.exists(state_path)):
        return {**out, "error": f"No saved 104.com.tw session at '{state_path}'."}

    states: dict[str, str] = {}
    with sync_playwright() as pw:
        browser = tool._launch_browser(pw, log)
        try:
            ctx = browser.new_context(storage_state=state_path, user_agent=tool._UA,
                                      locale="zh-TW", viewport={"width": 1366, "height": 900})
            page = ctx.new_page()
            # A signed-out job page still offers 應徵, which would read as "never
            # received" for every job: prove the session on the search page first,
            # exactly as an apply run does.
            pacing.pace(log)
            page.goto(_SESSION_CHECK_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)
            if tool._looks_logged_out(page):
                return {**out, "error": "Not logged in to 104.com.tw — refresh the session."}
            for n, job_id in enumerate(ids, 1):
                try:
                    state = read_state(page, job_id, log)
                except Exception as exc:  # noqa: BLE001 — one bad page never stops the pass
                    log(f"✗ {job_id}: {type(exc).__name__}: {exc}")
                    continue
                if state == "blocked":
                    out["stopped"] = (f"104 answered with its bot check at job {n} of {len(ids)}; "
                                      "run again later for the rest")
                    log(f"⚠ {out['stopped']}")
                    break
                states[job_id] = state
                log(f"[{n}/{len(ids)}] {job_id}: {state}")
        finally:
            browser.close()

    out["states"] = states
    for state in states.values():
        out["counts"][state] = out["counts"].get(state, 0) + 1
    if write:
        out.update(settle(ledger_path, states, release=release))
        if release:
            out["rows_settled"] = mark_not_received(
                [job_id for job_id, state in states.items() if state == "not_applied"], log)
    return out


def mark_not_received(job_ids: list[str], log: Callable[[str], None] = noop) -> int:
    """Tell the applications read model what the check found, so the released
    jobs stop showing as "unconfirmed". Never raises: the ledger is the truth."""
    try:
        from datetime import date

        from sqlmodel import Session

        from src.jobapply import tracker
        with Session(tracker._engine()) as session:
            changed = tracker.settle(
                session, "tw104_apply", job_ids,
                f"104 has no application for this job (checked {date.today().isoformat()}); "
                "released, a later run may apply again")
            session.commit()
        return changed
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ applications table not updated ({type(exc).__name__}: {exc})")
        return 0
