"""
Auto-apply (應徵) to job openings on 104.com.tw (Taiwan's 104 人力銀行).

This is a faithful Playwright port of the reference browser script
(ai_experiment/104/gemini/104_auto_apply_with_controls.js). 104's apply flow is
DOM-driven, not a clean JSON API: clicking 應徵 opens the in-page application
form (?apply=form), which contains a free-text 自我推薦信 (cover letter) textarea
pre-filled with your 系統預設 letter, then a 確認送出 button. We drive that DOM.

The cover letter IS free text (a `<textarea>`, max 2000 chars) — so a custom
`cover_letter` string is typed straight into it, overriding the default. The
resume (履歷) is chosen via a separate multiselect which we leave on the user's
default. When `cover_letter` is empty the site's 系統預設 letter is left in place.

Auth is a persisted browser session (cookies), created ONCE via
`scripts/104_login.py` — same pattern as the Shopee scraper. 104 guards password
login with captcha / SMS-OTP, so we never automate the login itself.

Flow per run:
  1. Load the job-search listing with the saved session; bail if logged out.
  2. Page through /jobs/search/?keyword=...&area=...&order=...&page=N.
  3. For each job card: read title + company; skip if already applied (已應徵).
  4. Optional second gate: an LLM `relevance_fn(title, meta)` decides whether the
     job is worth applying to (natural-language task_filter). Fails open.
  5. Apply: click 應徵, switch to the application tab, select the cover letter
     (a saved 推薦信 by name, or the site default), click 確認送出, and confirm
     the URL lands on /job/apply/done/. Only a confirmed done-URL counts as
     applied — a plain click is never trusted as success.
  6. `dry_run` (default) does everything EXCEPT the final 確認送出, so you can
     preview which jobs would be applied to without sending real applications.

The LLM here is only the relevance judge (which is why the automation runs with
whichever provider/model the run selected — gemini, openai, anthropic, ...). The
apply itself is pure DOM automation.

Scraper policy (per CLAUDE.md): return partial results + a `warnings` list
instead of raising; one bad job must never abort the whole run.

`run_tw104_apply(...)` is the primary entry point (the flow calls it directly
with an LLM-backed relevance_fn). `TW104ApplyTool` is a thin BaseTool wrapper for
catalog/agent parity.
"""
import os
from collections.abc import Callable

from crewai.tools import BaseTool
from pydantic import BaseModel

from src.automation.browser_session import session_state_path
from src.jobapply.core.funnel import Tally, clamp
from src.jobapply.tools import tw104_pacing as pacing
from src.jobapply.tools.ats_common import first_visible as _first_visible
from src.jobapply.tools.ats_common import ledger_claim, ledger_entry_blocks, load_ledger
from src.jobapply.tools.ats_common import noop as _noop
from src.jobapply.tools.tw104_questions import answer_company_questions
from src.jobapply.tools.tw104_session import (  # noqa: E402, F401, I001 — moved out; re-exported
    _BASE,
    _SEARCH,
    _looks_logged_out,
)

# Local apply ledger shared by every tw104_apply run (several may run at once —
# per_type.tw104_apply in src/config/concurrency.yaml). 104's own 已應徵 flag is
# read from a listing snapshot, so two concurrent runs with overlapping keywords
# could both see a job as new; the ledger claim (ats_common.ledger_claim) makes
# one of them skip it. Override with TW104_LEDGER.
DEFAULT_LEDGER_PATH = "data/tw104_applied.json"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Job ids (/job/<id>) and the 已應徵 "already applied" flag are extracted inside
# the page.evaluate() block in _collect_page_jobs (JS-side), not with Python
# regex/string constants — see that function.

# DOM selectors, mirroring the reference script. Kept as fallbacks-in-order lists
# because 104's markup uses hashed/utility class names that shift over time; the
# first selector that matches wins. Text-based locators (:has-text) are the most
# durable, so they lead where possible.
_APPLY_BTN_SELECTORS = [
    "button.apply-button__button",
    ".apply-button__button",
    "button:has-text('應徵')",
    "a:has-text('應徵')",
]
_CONFIRM_SEND_SELECTORS = [
    "button:has-text('確認送出')",
    "button:has-text('送出應徵')",
    "button:has-text('確定送出')",
]
# The 自我推薦信 (cover letter) free-text field on the application form. It's the
# only <textarea> on the apply page; the placeholder text is the most stable hook.
_COVER_LETTER_SELECTORS = [
    "textarea[placeholder*='自我推薦']",
    "textarea.form-control",
    "textarea",
]
_COVER_LETTER_MAX = 2000  # site's own limit (the counter reads "n/2000")
_DONE_URL_FRAGMENT = "/job/apply/done"


from src.jobapply.tools.tw104_listing import (  # noqa: E402, F401, I001 — moved out; re-exported
    _BOT_CHALLENGE_MARKERS,
    _CHALLENGE_REREADS,
    _bot_challenged,
    _collect_page_jobs,
    _search_url,
)


def _reread_challenged_page(page, keyword: str, area: str, order: str, page_num: int,
                            log: Callable, warnings: list, remote: bool = False,
                            part_time: bool = False) -> tuple[list[dict] | None, bool]:
    """Re-read a result page that came back as the bot challenge. Each hit starts
    a cooldown shared by EVERY tw104 run (tw104_pacing.cooldown, doubling per
    consecutive hit) — a lone run backing off while the others keep requesting
    only deepens the block. The re-read's pace() waits that cooldown out.
    Returns (jobs, still_challenged): jobs is the last read — None when it
    failed to load — and still_challenged says the interstitial never cleared."""
    jobs: list[dict] | None = []
    for _ in range(_CHALLENGE_REREADS):
        secs = pacing.cooldown()
        log(f"⚠ Page {page_num}: 104 answered with its bot check, not the listing; "
            f"all 104 runs pause, retrying in {secs:.0f}s")
        jobs = _collect_page_jobs(page, keyword, area, order, page_num, log, warnings,
                                  remote, part_time)
        if jobs:
            return jobs, False
        if jobs is not None and not _bot_challenged(page):
            return jobs, False            # the listing loaded and really is empty
    return jobs, jobs is not None


# ── apply funnel (DOM) ────────────────────────────────────────────────────────

def _fill_cover_letter(popup, cover_letter: str, log: Callable,
                       warnings: list, job_id: str) -> None:
    """Type a custom 自我推薦信 into the free-text textarea, overriding the site's
    系統預設 letter. When `cover_letter` is empty the default is left untouched.
    Never raises — a fill failure degrades to the default rather than aborting.

    104 is a Vue app, so we use fill() (which dispatches input events the model
    listens to) rather than setting .value directly."""
    text = (cover_letter or "").strip()
    if not text:
        return
    if len(text) > _COVER_LETTER_MAX:
        text = text[:_COVER_LETTER_MAX]
        warnings.append(f"{job_id}: cover letter truncated to {_COVER_LETTER_MAX} chars")
    box = _first_visible(popup, _COVER_LETTER_SELECTORS)
    if box is None:
        warnings.append(f"{job_id}: 自我推薦信 textarea not found; used site default")
        log("  · 自我推薦信 field not found — using site default letter")
        return
    try:
        box.fill(text, timeout=6000)
        log(f"  · 自我推薦信 set to custom text ({len(text)} chars)")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"{job_id}: could not fill 自我推薦信 ({exc}); used default")
        log(f"  · could not fill 自我推薦信 ({exc}) — using site default")


_DESCRIPTION_JS = """() => ['.job-description__content', '.job-requirement']
  .map(s => (document.querySelector(s) || {}).innerText || '').join('\\n').trim()"""


def _read_description(page) -> str:
    """工作內容 + 條件要求 of the open job page, "" when unreadable."""
    try:
        return str(page.evaluate(_DESCRIPTION_JS) or "")
    except Exception:  # noqa: BLE001
        return ""


def _add_highlights(popup, job: dict, jd: str, resumes, log: Callable, warnings: list) -> bool:
    """Add the tailored résumé's most relevant bullets below the letter already in
    the form (ours, or the site's 系統預設). 104's form takes no résumé file, so the
    letter is where tailoring can reach the employer. Never raises."""
    try:
        box = _first_visible(popup, _COVER_LETTER_SELECTORS)
        if box is None:
            return False
        letter = box.input_value(timeout=3000) or ""
        text = resumes.with_highlights(letter, job, jd, _COVER_LETTER_MAX)
        if text == letter.strip():
            log(f"  · {job['job_id']}: no tailored highlights added")
            return False
        box.fill(text, timeout=6000)
        log(f"  · {job['job_id']}: tailored highlights added to 自我推薦信 ({len(text)} chars)")
        return True
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"{job['job_id']}: tailored highlights not added ({type(exc).__name__})")
        return False


def _apply_to_job(context, page, job: dict, cover_letter: str, dry_run: bool,
                  log: Callable, warnings: list, on_submit: Callable | None = None,
                  answer_fn: Callable | None = None, resumes=None) -> dict:
    """Drive the apply funnel for a single job. Returns a result entry. The final
    確認送出 is skipped in dry-run. Success is ONLY a confirmed /job/apply/done/
    URL — a click alone is never trusted. ``on_submit`` is called immediately
    before the 確認送出 click (the ledger marks the job "pending" there)."""
    entry = {"job_id": job["job_id"], "url": job["url"],
             "title": job["title"], "company": job["company"]}

    # Open the job page and find its 應徵 button. The button is rendered
    # client-side (Vue) after domcontentloaded, so wait for one of the selectors
    # to appear rather than racing it with a fixed sleep — otherwise a slow render
    # spuriously reports "no 應徵 button" on a perfectly applicable job.
    apply_btn = None
    for attempt in range(1 + _CHALLENGE_REREADS):
        pacing.pace(log)
        page.goto(job["url"], wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_selector(", ".join(_APPLY_BTN_SELECTORS), timeout=12000)
        except Exception:  # noqa: BLE001 — genuinely-closed jobs never render one;
            pass          # after a 12s wait an extra sleep would not change the outcome
        apply_btn = _first_visible(page, _APPLY_BTN_SELECTORS)
        if apply_btn is not None or not _bot_challenged(page):
            break
        if attempt == _CHALLENGE_REREADS:
            entry.update(status="skipped", submitted=False, bot_check=True,
                         reason="104 answered the job page with its bot check — re-run later")
            warnings.append(f"{job['job_id']}: job page blocked by 104's bot check")
            return entry
        secs = pacing.cooldown()
        log(f"⚠ {job['job_id']}: 104 answered the job page with its bot check; "
            f"all 104 runs pause, retrying in {secs:.0f}s")
    if apply_btn is None:
        entry.update(status="skipped", submitted=False,
                     reason="no 應徵 button found (job closed or layout changed)")
        return entry
    # The listing's 已應徵 flag is a snapshot; the job page is current.
    try:
        btn_text = apply_btn.inner_text(timeout=2000) or ""
    except Exception:  # noqa: BLE001
        btn_text = ""
    if "已應徵" in btn_text:
        entry.update(status="skipped", submitted=False, reason="already applied (已應徵)")
        return entry

    jd = _read_description(page) if resumes is not None else ""

    # Clicking 應徵 usually opens the application in a new tab; handle both a
    # popup and same-tab navigation.
    popup = None
    pacing.pace(log)  # the click opens the application form: another request
    try:
        with context.expect_page(timeout=6000) as pop_info:
            apply_btn.click(timeout=6000)
        popup = pop_info.value
        popup.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:  # noqa: BLE001 — no popup: the form likely opened in-page
        popup = page
        page.wait_for_timeout(1500)

    try:
        popup.wait_for_timeout(1000)
        _fill_cover_letter(popup, cover_letter, log, warnings, job["job_id"])

        # 公司提問: 104 refuses a form with a required question left blank, so
        # sending it would only look like an unconfirmed submit. Never guessed.
        ask = None
        if answer_fn is not None:
            def ask(label, kind, options, _job=job):
                return answer_fn(label, kind, options, _job)
        unanswered = answer_company_questions(popup, log, ask=ask)
        if unanswered:
            entry.update(status="skipped", submitted=False, unanswered=unanswered,
                         reason="公司提問 we won't guess: "
                                + "; ".join(q[:60] for q in unanswered[:3]))
            log(f"↷ {job['job_id']}: {len(unanswered)} 公司提問 without a saved answer — not sent")
            return entry

        if resumes is not None:
            entry["resume_tailored"] = _add_highlights(popup, job, jd, resumes, log, warnings)

        if dry_run:
            entry.update(status="prepared", submitted=False, reason="dry_run")
            log(f"✓ {job['job_id']}: application prepared (dry-run, NOT sent)")
            return entry

        send = _first_visible(popup, _CONFIRM_SEND_SELECTORS)
        if send is None:
            entry.update(status="failed", submitted=False,
                         reason="no 確認送出 button found on application page")
            return entry
        if on_submit is not None and on_submit() is False:
            # Our ledger claim went stale and another run took the job.
            entry.update(status="skipped", submitted=False,
                         reason="claim lost to another run before Submit — not sent")
            log(f"↷ {job['job_id']}: claim lost before Submit — not sending")
            return entry
        send.click(timeout=8000)
        # Confirm the site navigated to the done page — the only trusted signal.
        applied = False
        for _ in range(12):
            try:
                if _DONE_URL_FRAGMENT in popup.url:
                    applied = True
                    break
            except Exception:  # noqa: BLE001
                pass
            popup.wait_for_timeout(500)
        if applied:
            entry.update(status="submitted", submitted=True,
                         confirmation="landed on /job/apply/done/")
            log(f"✓ {job['job_id']}: 應徵 submitted AND confirmed by site")
        else:
            entry.update(status="unconfirmed", submitted=False,
                         reason="clicked 確認送出 but never reached /job/apply/done/")
            log(f"⚠ {job['job_id']}: submit unconfirmed — NOT counting as applied")
        return entry
    finally:
        # Close the popup tab so it doesn't accumulate; keep the main page.
        if popup is not None and popup is not page:
            try:
                popup.close()
            except Exception:  # noqa: BLE001
                pass


# ── orchestration ────────────────────────────────────────────────────────────

class BrowserNotInstalled(RuntimeError):
    """Neither Playwright's bundled Chromium nor a system Chrome could launch."""


_INSTALL_HINT = "uv run playwright install chromium"


def _missing_executable(exc: BaseException) -> bool:
    msg = str(exc)
    return "Executable doesn't exist" in msg or "playwright install" in msg


def _launch_browser(pw, log: Callable[[str], None]):
    """Launch the headed browser 104 needs.

    104 serves headless browsers an empty result list, so runs report "found 0
    jobs" while the site has thousands; a visible window renders results
    reliably. (Headless needs a virtual display, e.g. Xvfb, on a server.)

    Playwright's bundled Chromium is pinned to the installed playwright version,
    so a `uv sync` that bumps playwright leaves it missing until someone re-runs
    `playwright install`. Fall back to the system Chrome then, and if that is not
    there either, raise :class:`BrowserNotInstalled` naming the fix instead of
    surfacing Playwright's raw banner as the run error."""
    kwargs = {"headless": False, "args": ["--disable-blink-features=AutomationControlled"]}
    try:
        return pw.chromium.launch(**kwargs)
    except Exception as exc:  # noqa: BLE001 — classified below
        if not _missing_executable(exc):
            raise
        log("⚠ Playwright's Chromium is not installed — falling back to system Chrome "
            f"(run `{_INSTALL_HINT}` to fix)")
    try:
        return pw.chromium.launch(channel="chrome", **kwargs)
    except Exception as exc:  # noqa: BLE001 — no usable browser at all
        raise BrowserNotInstalled(
            "No browser available for 104.com.tw: Playwright's Chromium is not "
            "installed (or is out of date for the installed playwright) and system "
            f"Chrome could not start. Run `{_INSTALL_HINT}` and retry."
        ) from exc


def run_tw104_apply(
    *,
    keyword: str,
    area: str = "",
    order: str = "1",
    max_applications: int = 5,
    max_pages: int = 10,
    cover_letter: str = "",
    remote: bool = False,
    part_time: bool = False,
    dry_run: bool = True,
    relevance_fn: Callable[[str, str], tuple[bool, str]] | None = None,
    log: Callable[[str], None] | None = None,
    state_path: str | None = None,
    ledger_path: str | None = None,
    answer_fn: Callable[[str, str, list[str], dict], str] | None = None,
    resumes=None,
) -> dict:
    """Load the saved 104 session and auto-apply to open jobs matching a keyword.

    ``max_applications`` is the number of jobs to actually apply to (prepare, in
    dry-run); the scanner auto-advances through listing pages — skipping jobs
    already applied to or filtered out — until it reaches that target or runs out
    of new jobs (up to ``max_pages``). See the module docstring.

    ``answer_fn(label, kind, options, job) -> str`` answers a required 公司提問 the
    saved answers miss ("" = declined); without it such a job is skipped.

    ``resumes`` (``job_resumes.JobResumes``) adds the most relevant bullets of a
    résumé rewritten for the job to its letter."""
    from playwright.sync_api import sync_playwright

    log = log or _noop
    relevance_fn = relevance_fn or (lambda _t, _m: (True, ""))
    state_path = state_path or session_state_path("tw104")
    ledger_path = ledger_path or os.getenv("TW104_LEDGER", DEFAULT_LEDGER_PATH)
    max_applications = clamp(max_applications, 1000)
    max_pages = clamp(max_pages, 500)

    base = {"keyword": keyword, "area": area, "dry_run": dry_run,
            "applied": [], "skipped": [], "warnings": []}

    if not (state_path and os.path.exists(state_path)):
        return {**base, "error": (
            f"No saved 104.com.tw session at '{state_path}'. Run "
            "`uv run python scripts/104_login.py` once to log in and save it."
        )}

    warnings: list[str] = []
    with sync_playwright() as pw:
        try:
            browser = _launch_browser(pw, log)
        except BrowserNotInstalled as exc:
            return {**base, "error": str(exc)}
        ctx = browser.new_context(
            storage_state=state_path,
            user_agent=_UA,
            locale="zh-TW",
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.new_page()
        try:
            # Warm the session on the search page and confirm we're logged in.
            first_url = _search_url(keyword, area, order, 1, remote, part_time)
            log(f"Opening {first_url}")
            pacing.pace(log)
            page.goto(first_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)
            if _looks_logged_out(page):
                return {**base, "error": (
                    "Not logged in to 104.com.tw. The saved session may have "
                    "expired — re-run `uv run python scripts/104_login.py`."
                )}
            log("✓ Authenticated with 104.com.tw")

            # Snapshot for the cheap pre-check; ledger_claim re-reads the file
            # under the lock right before applying, so concurrent runs are seen.
            ledger = load_ledger(ledger_path)
            tally = Tally(log, dry_run=dry_run)
            applied, skipped = tally.applied, tally.skipped
            seen: set[str] = set()
            pages_scanned = 0
            page_num = 1
            incomplete = ""

            while len(applied) < max_applications and page_num <= max_pages:
                jobs = _collect_page_jobs(page, keyword, area, order, page_num,
                                          log, warnings, remote, part_time,
                                          navigate=pages_scanned > 0 or page_num > 1)
                if jobs is None:
                    # Transient load/parse failure — skip to the next page rather
                    # than treating it as end-of-results and aborting the run.
                    page_num += 1
                    continue
                if not jobs and _bot_challenged(page):
                    # Not an end-of-listing: stopping here would report a
                    # blocked run as a finished one.
                    jobs, challenged = _reread_challenged_page(
                        page, keyword, area, order, page_num, log, warnings, remote, part_time)
                    if challenged:
                        tries = _CHALLENGE_REREADS + 1
                        incomplete = (
                            f"page {page_num}: 104 answered with its bot check {tries} times "
                            f"— the listing was not read to its end; re-run later, with "
                            f"fewer runs at once")
                        warnings.append(incomplete)
                        log(f"⚠ {incomplete}")
                        break
                    if jobs is None:      # the re-read failed to load: same as above
                        page_num += 1
                        continue
                if jobs:
                    pacing.clear()        # a clean read resets the cooldown strikes
                new_jobs = [j for j in jobs if j["job_id"] and j["job_id"] not in seen]
                if not new_jobs:
                    log(f"No new jobs on page {page_num}; reached the end.")
                    break
                for j in new_jobs:
                    seen.add(j["job_id"])
                pages_scanned += 1

                for job in new_jobs:
                    if len(applied) >= max_applications:
                        break
                    tally.scanned += 1
                    jid = job["job_id"]
                    log(f"[{len(applied)}/{max_applications} applied | scan #{tally.scanned}] "
                        f"{jid} — {job['title'][:60]}")
                    try:
                        if job["applied"]:
                            tally.skip(job, jid, "already applied (已應徵)", note="already applied")
                            continue
                        prior = ledger.get(jid)
                        claimed = isinstance(prior, dict) and prior.get("status") == "claimed"
                        # A "claimed" entry is left to ledger_claim below (live → skip,
                        # stale → re-take); applied / pending are skipped here.
                        if prior is not None and not claimed and ledger_entry_blocks(prior):
                            pending = isinstance(prior, dict) and prior.get("status") == "pending"
                            tally.skip(job, jid, (
                                "submitted on an earlier run but never confirmed (ledger) — check "
                                "104 → 應徵紀錄; remove it from the ledger to retry") if pending
                                else "already applied (ledger)",
                                note="earlier submission unconfirmed" if pending else "already applied")
                            continue

                        # Second gate: LLM relevance (fails open).
                        meta = f"公司：{job['company']}" if job["company"] else ""
                        if not tally.relevant(relevance_fn, job, jid, job["title"], meta):
                            continue

                        # Reserve the job in the ledger file so a concurrent
                        # run never applies to it too. "pending" is written right
                        # before 確認送出, so an unconfirmed submit, an exception
                        # or a crash after the click is never resent.
                        with ledger_claim(ledger_path, jid, job, dry_run=dry_run) as claim:
                            if not claim:
                                tally.skip(job, jid, "already applied (ledger, another run)",
                                           note="applied / being applied by another run")
                                continue
                            entry = _apply_to_job(ctx, page, job, cover_letter, dry_run, log,
                                                  warnings, None if dry_run else claim.submitting,
                                                  *((answer_fn,) if answer_fn else ()),
                                                  **({"resumes": resumes} if resumes else {}))
                            if tally.record(entry):
                                if entry.get("submitted"):
                                    claim.confirmed()
                                    ledger[jid] = {"status": "applied"}
                            elif not dry_run and entry.get("status") == "unconfirmed":
                                claim.submitting()  # 確認送出 was clicked
                                ledger[jid] = {"status": "pending"}
                    except Exception as exc:  # noqa: BLE001 — one bad job never stops the run
                        tally.failed(job, jid, exc)

                page_num += 1

            warnings_out = warnings[:50]
            scanned = tally.scanned
            if scanned == 0:
                return {**base, "jobs_found": 0, "warnings": warnings_out,
                        "incomplete": bool(incomplete),
                        "summary": (f"No jobs read for keyword '{keyword}': 104 answered "
                                    f"with its bot check instead of the listing; re-run later."
                                    if incomplete else
                                    f"No open jobs found for keyword '{keyword}'.")}

            summary = (
                f"Keyword '{keyword}': {scanned} job(s) scanned across "
                f"{pages_scanned} page(s), {len(applied)} {tally.verb}, "
                f"{len(skipped)} skipped"
            ) + tally.filtered_note()
            if incomplete:
                summary += (f" Listing incomplete: stopped at page {page_num}, where 104 "
                            f"answered with its bot check — re-run later.")
            return {
                **base,
                "jobs_found": scanned,
                "pages_scanned": pages_scanned,
                "applied": applied,
                "skipped": skipped,
                **tally.counts(),
                "warnings": warnings_out,
                "incomplete": bool(incomplete),
                "summary": summary,
            }
        finally:
            browser.close()


# ── BaseTool wrapper (no relevance gate; catalog/agent parity) ────────────────

class TW104ApplyInput(BaseModel):
    keyword: str
    area: str = ""
    order: str = "1"
    max_applications: int = 5
    max_pages: int = 10
    cover_letter: str = ""
    remote: bool = False
    part_time: bool = False
    dry_run: bool = True


class TW104ApplyTool(BaseTool):
    name: str = "tw104_apply"
    description: str = (
        "Log in to 104.com.tw (via a saved session) and auto-apply (應徵) to open "
        "jobs matching a keyword. Args: keyword, area (104 area codes, optional), "
        "order, max_applications, max_pages, cover_letter (custom 自我推薦信 free "
        "text, optional), remote (只搜完全遠端職缺), part_time (只搜兼職職缺), dry_run. "
        "Skips already-applied jobs and submits only when "
        "dry_run is false (a confirmed /job/apply/done/ URL is required)."
    )
    args_schema: type[BaseModel] = TW104ApplyInput

    def _run(self, keyword: str, area: str = "", order: str = "1",
             max_applications: int = 5, max_pages: int = 10,
             cover_letter: str = "", remote: bool = False,
             part_time: bool = False, dry_run: bool = True) -> dict:
        try:
            return run_tw104_apply(
                keyword=keyword, area=area, order=order,
                max_applications=max_applications, max_pages=max_pages,
                cover_letter=cover_letter, remote=remote, part_time=part_time,
                dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            return {"keyword": keyword, "applied": [], "skipped": [],
                    "warnings": [], "error": f"{type(exc).__name__}: {exc}"}
