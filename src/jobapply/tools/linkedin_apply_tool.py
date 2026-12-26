"""
Auto-apply to LinkedIn "Easy Apply" job openings.

A Playwright port of the reference browser scripts (yennanliu/linkedin-skill and
ai_experiment/linkedin/gemini). LinkedIn's Easy Apply is a DOM-driven multi-step
modal, not a clean JSON API: clicking "Easy Apply" opens a dialog that may span
several pages (contact info → screening questions → resume → review → submit). We
drive that DOM: fill each page's fields with sensible defaults, click
Next/Review, and finally Submit — confirming the "application was sent" banner.

Auth is a persisted browser session (cookies), created ONCE via
`scripts/linkedin_login.py` — same pattern as the 104 / Shopee / tasker scrapers.
LinkedIn guards login with 2FA / CAPTCHA, so we never automate the login itself.

Flow per run:
  1. Load the jobs-search listing with the saved session; bail if logged out.
  2. Page through /jobs/search-results/?keywords=...&geoId=...&f_AL=true&start=N
     (`f_AL=true` is LinkedIn's own "Easy Apply" filter). The location text is
     resolved to a LinkedIn geoId first — the search UI ignores `location=`.
     `keywords` may hold several search terms ("Forward Deployed Engineer, AI
     Engineer、FDE" or a list) — each is searched in turn (up to `max_pages`
     each), sharing one de-dup set and one `max_applications` budget.
     A blank / "worldwide" location has no geoId LinkedIn honours (it reuses
     the account's last location), so it warns and a live run refuses.
  3. For each job card: read title + company; skip if already applied. With
     `job_types` (or `include_external`) the posting JSON is read: a job whose
     employment type isn't wanted is skipped (the search UI drops `f_JT`), and
     with `include_external` an off-site-apply job is listed in `external[]`
     (routed to its ATS) — never opened or submitted here.
  4. Optional second gate: an LLM `relevance_fn(title, meta)` decides whether the
     job is worth applying to (natural-language task_filter). Fails open.
  5. Apply: click "Easy Apply", walk the modal (fill defaults → Next/Review →
     Submit), and confirm the site shows "application was sent". Only a confirmed
     success banner counts as applied — a plain click is never trusted.
  6. `dry_run` (default) does everything EXCEPT the final Submit: it fills the
     form, then dismisses & discards the draft, so you can preview which jobs
     would be applied to without sending real applications.

The LLM here is only the relevance judge (so the automation runs with whichever
provider/model the run selected). The apply itself is pure DOM automation.

Volume: every listing page, job page and posting lookup is paid for out of one
daily budget shared by all runs (tools/linkedin_pacing.py). The run stops with
its partial results when the budget is gone, when LinkedIn restricts or throttles
the account, or when several Easy Apply forms in a row do not open.

Scraper policy (per CLAUDE.md): return partial results + a `warnings` list
instead of raising; one bad job must never abort the whole run.

`run_linkedin_apply(...)` is the primary entry point (the flow calls it directly
with an LLM-backed relevance_fn). `LinkedInApplyTool` is a thin BaseTool wrapper
for catalog/agent parity.
"""
import os
from collections.abc import Callable

from crewai.tools import BaseTool
from pydantic import BaseModel

from src.automation.browser_session import session_state_path
from src.jobapply.tools import linkedin_pacing as pacing
from src.jobapply.tools.ats_common import launch_browser
from src.jobapply.tools.ats_common import noop as _noop
from src.jobapply.tools.linkedin_listing import (  # noqa: E402, F401, I001 — moved out; re-exported
    _ANYWHERE_WORDS,
    _CARD_SELECTOR,
    _GEO_ALIASES,
    _GEO_FALLBACK,
    _GEO_TYPEAHEAD,
    _IGNORED_GEO_IDS,
    _JOB_TYPE_CODES,
    _KEYWORD_SPLIT,
    _READ_CARDS_JS,
    _VERIFIED_SUFFIX,
    MAX_SEARCH_TERMS,
    _anywhere_message,
    _clean_title,
    _collect_page_jobs,
    _resolve_geo_id,
    _search_url,
    _wants_geo,
    job_type_codes,
    split_keywords,
)
from src.jobapply.tools.linkedin_session import (  # noqa: E402, F401, I001 — moved out; re-exported
    _AUTHED_SELECTORS,
    _BASE,
    _JOB_VIEW,
    _LOGIN_URL_MARKERS,
    _SEARCH,
    _looks_logged_out,
    _open,
    _stop_if_refused,
)


def _launch_browser(pw):
    """Launch Chrome the same way the login script does, so the session is
    REPLAYED in the same browser that CREATED it. LinkedIn fingerprints the
    browser: replaying a real-Chrome login inside bundled Chromium — or under a
    hard-coded User-Agent — gets the session rejected (guest / authwall page).
    So: real installed Chrome with its native UA, bundled Chromium as fallback."""
    return launch_browser(pw, headless=False)

from src.jobapply.tools.linkedin_funnel import (  # noqa: E402, F401, I001 — moved out; re-exported
    MAX_UNOPENED_FORMS,
    _DAILY_LIMIT_TEXT,
    _DISCARD_SELECTORS,
    _DISMISS_SELECTORS,
    _EASY_APPLY_SELECTORS,
    _FILL_JS,
    _LIMIT_STATUS,
    _MAX_MODAL_STEPS,
    _MODAL_NOT_OPEN,
    _MODAL_SELECTOR,
    _NEXT_SELECTORS,
    _POST_SUBMIT_DISMISS_SELECTORS,
    _STEP_POLL_MS,
    _STEP_READY_TIMEOUT_MS,
    _SUBMIT_SELECTORS,
    _SUCCESS_TEXTS,
    _apply_to_job,
    _dismiss_and_discard,
    _dismiss_post_submit,
    _has_form_error,
    _hit_daily_limit,
    _limit_entry,
    _modal_first_visible,
    _note_dropped_filters,
    _wait_for_modal_step,
)


from src.jobapply.tools.linkedin_postings import (  # noqa: E402, F401, I001 — moved out; re-exported
    _EMPLOYMENT_STATUS,
    _MANUAL_ATS,
    _POSTING_API,
    _POSTING_HEADERS,
    _WANTED_AS_LINKEDIN,
    _fetch_job_posting,
    _walk_json,
    ats_boards_string,
    external_entry,
    job_type_skip_reason,
    parse_job_posting,
    wanted_employment_types,
)


# ── orchestration ────────────────────────────────────────────────────────────

def run_linkedin_apply(
    *,
    keywords: str | list[str],
    location: str = "Taiwan",
    remote: bool = False,
    job_types: str | list[str] = "",
    phone: str = "",
    nationality: str = "Taiwanese",
    years_experience: int = 3,
    max_applications: int = 5,
    max_pages: int = 10,
    dry_run: bool = True,
    include_external: bool = False,
    external_only: bool = False,
    relevance_fn: Callable[[str, str], tuple[bool, str]] | None = None,
    log: Callable[[str], None] | None = None,
    state_path: str | None = None,
    posting_fn: Callable | None = None,
) -> dict:
    """Load the saved LinkedIn session and auto-apply to Easy Apply jobs matching
    a keyword.

    ``max_applications`` is the number of jobs to actually apply to (prepare, in
    dry-run); the scanner auto-advances through listing pages — skipping jobs
    already applied to or filtered out — until it reaches that target or runs out
    of new jobs (up to ``max_pages``). Several search terms (see
    ``split_keywords``) are scanned one after another, each up to ``max_pages``,
    sharing the de-dup set and the application budget. See the module docstring.

    ``job_types`` is enforced per job from the posting's employment type (the
    search UI drops ``f_JT``); a failed lookup keeps the job (fail-open).
    ``include_external`` also searches jobs that apply on the employer's site:
    they are never opened or submitted here, only listed in ``external[]`` with
    the routed ATS, and ``ats_boards`` joins the ones ``ats_apply`` can take.
    ``external_only`` (implies ``include_external``) never opens an Easy Apply
    job at all — so LinkedIn's daily Easy Apply limit can't stop the scan — and
    ``max_applications`` then counts the external jobs on an ATS ``ats_apply``
    supports: feed ``ats_boards`` to an ``ats_apply`` step to apply to them.
    ``posting_fn(page, job_id) -> dict`` overrides the posting lookup (tests)."""
    from playwright.sync_api import sync_playwright

    log = log or _noop
    include_external = include_external or external_only
    relevance_fn = relevance_fn or (lambda _t, _m: (True, ""))
    state_path = state_path or session_state_path("linkedin")
    max_applications = max(1, min(int(max_applications), 1000))
    max_pages = max(1, min(int(max_pages), 500))
    try:
        years = int(years_experience)  # preserve an explicit 0 (entry-level)
    except (TypeError, ValueError):
        years = 3
    profile = {
        "phone": (phone or "").strip(),
        "email": "",
        "location": (location or "").strip(),
        "nationality": (nationality or "").strip(),
        "years": years,
        "salary": "0",
    }

    terms = split_keywords(keywords)
    keywords_label = ", ".join(terms)
    base = {"keywords": keywords_label, "search_terms": terms, "location": location,
            "dry_run": dry_run, "applied": [], "skipped": [], "warnings": []}
    if include_external:
        base.update(include_external=True, external=[], ats_boards="")
    if external_only:
        base["external_only"] = True
    if not terms:
        # An empty keyword search matches every job — never run (or submit) one.
        return {**base, "keywords": str(keywords or ""), "error": (
            f"No search terms in keywords {keywords!r}; give at least one keyword."
        )}

    jt_codes, bad_types = job_type_codes(job_types)
    if bad_types:
        # Dropping an unknown type would widen the search (e.g. to full-time
        # jobs) and a live run would submit there — refuse instead.
        return {**base, "error": (
            f"Job type(s) not understood: {', '.join(bad_types)}. Use any of: "
            "full-time, part-time, contract, freelance, temporary, internship."
        )}
    if jt_codes:
        base["job_types"] = jt_codes
    wanted_types = wanted_employment_types(job_types)
    wanted_label = ", ".join(sorted(t.replace("_", "-") for t in wanted_types))
    posting_fn = posting_fn or _fetch_job_posting

    if not (state_path and os.path.exists(state_path)):
        return {**base, "error": (
            f"No saved LinkedIn session at '{state_path}'. Run "
            "`uv run python scripts/linkedin_login.py` once to log in and save it."
        )}

    try:
        pacing.check()  # blocked or out of budget: don't even open a browser
    except pacing.LinkedInStop as stop:
        return {**base, "error": f"{stop}. No request was made."}

    warnings: list[str] = []
    with sync_playwright() as pw:
        # LinkedIn aggressively bot-blocks headless browsers (empty results /
        # auth walls). A visible window renders results reliably, and matching the
        # login browser keeps the saved session valid. (Headless needs a virtual
        # display, e.g. Xvfb, on a server.)
        browser = _launch_browser(pw)
        ctx = browser.new_context(
            storage_state=state_path,
            locale="en-US",
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.new_page()
        try:
            geo_id, geo_name = _resolve_geo_id(location, log, warnings)
            if geo_id:
                log(f"Location '{location}' → LinkedIn geoId {geo_id} ({geo_name})")
            elif not _wants_geo(location):
                # Blank / "worldwide" / "remote": LinkedIn has no worldwide
                # search and reuses the last-searched location instead.
                msg = _anywhere_message(location)
                if not dry_run:
                    return {**base, "warnings": warnings[:50], "error": (
                        msg + " Refusing a live run that could submit "
                        "applications in an unknown market.")}
                warnings.append(msg)
                log(f"⚠ {msg}")
            elif not dry_run:
                # Without a geoId LinkedIn reuses the account's last location, so
                # a live run would submit applications in the wrong market.
                return {**base, "warnings": warnings[:50], "error": (
                    f"Could not resolve location '{location}' to a LinkedIn geoId; "
                    "refusing to submit applications in an unknown market. Use a "
                    "country/city name LinkedIn recognises, or pass a numeric geoId."
                )}
            easy_only = not include_external
            first_url = _search_url(terms[0], location, 1, remote, geo_id, jt_codes,
                                    easy_only)
            log(f"Opening {first_url}")
            try:
                _open(page, first_url, log)
                page.wait_for_timeout(2000)
                pacing.stop_if_restricted(page)
            except pacing.LinkedInStop as stop:
                return {**base, "warnings": warnings[:50], "error": str(stop)}
            if _looks_logged_out(page):
                return {**base, "error": (
                    "Not logged in to LinkedIn. The saved session may have "
                    "expired — re-run `uv run python scripts/linkedin_login.py`."
                )}
            log("✓ Authenticated with LinkedIn")
            _note_dropped_filters(page, jt_codes, remote, log, warnings)

            applied: list[dict] = []
            skipped: list[dict] = []
            external: list[dict] = []
            seen: set[str] = set()
            scanned = 0
            filtered = 0
            limit_hit = False
            stopped = ""          # why the run gave up on LinkedIn early
            unopened = 0          # Easy Apply forms in a row that didn't open
            pages_scanned = 0
            # Seeded with every term so a term the budget never reached reads 0,
            # not absent.
            per_term: dict[str, int] = dict.fromkeys(terms, 0)

            def progress() -> int:
                # external_only: the budget is ATS-supported external jobs found.
                if external_only:
                    return sum(1 for e in external if e["ats_supported"])
                return len(applied)
            unit = "ATS-supported external" if external_only else "applied"

            def judge(job: dict) -> bool:
                """LLM relevance gate; records a rejected job. Fails open — a
                raising judge must never silently drop a good job."""
                nonlocal filtered
                jid = job["job_id"]
                meta = f"Company: {job['company']}" if job["company"] else ""
                try:
                    keep, why = relevance_fn(job["title"], meta)
                except Exception as exc:  # noqa: BLE001
                    keep, why = True, ""
                    log(f"⚠ {jid}: relevance filter errored ({exc}); keeping (fail-open)")
                if not keep:
                    reason = f"filtered out: {why}" if why else "filtered out by task_filter"
                    job.update(status="skipped", reason=reason, filtered=True)
                    log(f"↷ {jid}: {reason} — next")
                    skipped.append(job)
                    filtered += 1
                return keep

            for t_idx, term in enumerate(terms, 1):
                if progress() >= max_applications or limit_hit or stopped:
                    break
                if len(terms) > 1:
                    log(f"🔎 Search term {t_idx}/{len(terms)}: '{term}'")
                scanned_before = scanned
                page_num = 1
                prev_ids: set[str] = set()

                while progress() < max_applications and page_num <= max_pages:
                    try:
                        jobs = _collect_page_jobs(page, term, location, page_num,
                                                  log, warnings, remote, geo_id, jt_codes,
                                                  easy_only,
                                                  navigate=(t_idx, page_num) != (1, 1))
                    except pacing.LinkedInStop as stop:
                        stopped = str(stop)
                        break
                    if jobs is None:
                        page_num += 1
                        continue
                    page_ids = {j["job_id"] for j in jobs if j["job_id"]}
                    if not page_ids or page_ids == prev_ids:
                        # Empty page, or LinkedIn re-serving the last page past the end.
                        log(f"No new jobs on page {page_num} for '{term}'; reached the end.")
                        break
                    prev_ids = page_ids
                    new_jobs = [j for j in jobs if j["job_id"] and j["job_id"] not in seen]
                    if not new_jobs:
                        # Every job here already came up (e.g. under an earlier search
                        # term) — keep paging rather than abandon this term.
                        log(f"Page {page_num} for '{term}': all {len(page_ids)} job(s) "
                            "already seen — next page")
                        page_num += 1
                        continue
                    for j in new_jobs:
                        seen.add(j["job_id"])
                    pages_scanned += 1

                    for job in new_jobs:
                        if progress() >= max_applications:
                            break
                        scanned += 1
                        jid = job["job_id"]
                        log(f"[{progress()}/{max_applications} {unit} | scan #{scanned}] "
                            f"{jid} — {job['title'][:60]}")
                        try:
                            if job["applied"]:
                                job.update(status="skipped", reason="already applied")
                                log(f"↷ {jid}: already applied — next")
                                skipped.append(job)
                                continue

                            # Judged on the card's title first: that costs no
                            # LinkedIn request, a posting lookup does.
                            # (external_only judges after its lookup, below.)
                            if not external_only and not judge(job):
                                continue

                            # Posting details: the real job-type filter (the search
                            # UI drops f_JT) and, with include_external, the apply
                            # method. Fail open: a failed lookup keeps the job.
                            posting = None
                            if wanted_types or include_external:
                                try:
                                    posting = pacing.cached_posting(jid)
                                    if posting is None:
                                        pacing.spend(log, sleep=lambda secs: page.wait_for_timeout(
                                            secs * 1000))
                                        posting = posting_fn(page, jid)
                                        if posting.get("employment_type"):
                                            pacing.store_posting(jid, posting)
                                except pacing.LinkedInStop:
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    msg = (f"{jid}: posting lookup failed ({exc}); "
                                           "keeping job (fail-open)")
                                    warnings.append(msg)
                                    log(f"⚠ {msg}")
                            if posting and posting.get("employment_label"):
                                job["employment_type"] = posting["employment_label"]
                            why_type = job_type_skip_reason(posting or {}, wanted_types,
                                                            wanted_label)
                            if why_type:
                                job.update(status="skipped", reason=why_type)
                                log(f"↷ {jid}: {why_type} — next")
                                skipped.append(job)
                                continue

                            if external_only and not (posting and posting.get("easy_apply") is False):
                                # Never open an Easy Apply job (or one whose apply
                                # method couldn't be read) in this mode — skipped
                                # before the relevance judge, which would be wasted.
                                why = ("Easy Apply job (external_only)"
                                       if posting and posting.get("easy_apply") is True
                                       else "apply method unknown (external_only)")
                                job.update(status="skipped", reason=why)
                                log(f"↷ {jid}: {why} — next")
                                skipped.append(job)
                                continue

                            if external_only and not judge(job):
                                continue

                            if include_external and posting and posting.get("easy_apply") is False:
                                # Applies on the employer's site: never opened or
                                # submitted here — listed for ats_apply / by hand.
                                if posting.get("closed"):
                                    job.update(status="skipped", reason="job closed")
                                    log(f"↷ {jid}: job closed — next")
                                    skipped.append(job)
                                elif not posting.get("apply_url"):
                                    job.update(status="skipped",
                                               reason="external apply without an apply URL")
                                    log(f"↷ {jid}: external apply, no apply URL — next")
                                    skipped.append(job)
                                else:
                                    ext = external_entry(job, posting)
                                    external.append(ext)
                                    log(f"→ {jid}: external apply on "
                                        f"{ext['ats'] or 'employer site'} — listed in external[]")
                                continue

                            entry = _apply_to_job(page, job, profile, dry_run, log, warnings)
                            if entry.get("status") == _LIMIT_STATUS:
                                limit_hit = True
                                msg = ("LinkedIn daily Easy Apply limit reached — stopping; "
                                       "retry tomorrow")
                                warnings.append(msg)
                                log(f"⛔ {msg}")
                                break
                            if entry.get("status") in ("prepared", "submitted"):
                                applied.append(entry)
                            else:
                                skipped.append(entry)
                            unopened = unopened + 1 if entry.get("reason") == _MODAL_NOT_OPEN else 0
                            if unopened >= MAX_UNOPENED_FORMS:
                                stopped = (f"{unopened} Easy Apply forms in a row did not open; "
                                           "LinkedIn is likely refusing this account for now")
                                break
                            page.wait_for_timeout(2500)  # human-like pause between jobs
                        except pacing.LinkedInStop as stop:
                            stopped = str(stop)
                            job.update(status="skipped", reason="not processed: run stopped early")
                            skipped.append(job)
                            break
                        except Exception as exc:  # noqa: BLE001 — one bad job never stops the run
                            unopened = 0  # not a refusal to open the form
                            job.update(status="failed",
                                       reason=f"{type(exc).__name__}: {exc}")
                            log(f"✗ {jid}: {type(exc).__name__}: {exc}")
                            skipped.append(job)

                    if limit_hit or stopped:
                        break
                    page_num += 1
                per_term[term] = scanned - scanned_before

            if stopped:
                warnings.insert(0, f"Stopped early: {stopped}")
                log(f"⛔ Stopped early: {stopped}")
            warnings_out = warnings[:50]
            if stopped and scanned == 0:
                return {**base, "warnings": warnings_out, "error": stopped}
            if scanned == 0:
                return {**base, "jobs_found": 0, "warnings": warnings_out,
                        "summary": (f"No {'' if include_external else 'Easy Apply '}"
                                    f"jobs found for '{keywords_label}'.")}
            ext_out = {}
            if include_external:
                ext_out = {"external": external, "external_count": len(external),
                           "ats_boards": ats_boards_string(external)}

            submitted_n = sum(1 for e in applied if e.get("submitted"))
            verb = "prepared (dry-run)" if dry_run else "submitted & confirmed"
            summary = (f"'{keywords_label}': {scanned} job(s) scanned across "
                       f"{pages_scanned} page(s), ")
            if not external_only:
                summary += f"{len(applied)} {verb}, "
            summary += f"{len(skipped)} skipped"
            summary += f" ({filtered} filtered by task_filter)." if filtered else "."
            if include_external:
                n_ats = sum(1 for e in external if e["ats_supported"])
                summary += (f" {len(external)} external-apply job(s) listed "
                            f"({n_ats} on an ATS ats_apply supports).")
            if limit_hit:
                summary += " Stopped early: LinkedIn's daily Easy Apply limit was reached."
            if stopped:
                summary += f" Stopped early: {stopped}."
            return {
                **base,
                **ext_out,
                "jobs_found": scanned,
                "pages_scanned": pages_scanned,
                "jobs_by_term": per_term,
                "applied": applied,
                "skipped": skipped,
                "applied_count": len(applied),
                "submitted_count": submitted_n,
                "skipped_count": len(skipped),
                "filtered_count": filtered,
                "warnings": warnings_out,
                "limit_reached": limit_hit,
                "stopped_reason": stopped,
                "summary": summary,
            }
        finally:
            browser.close()


# ── BaseTool wrapper (no relevance gate; catalog/agent parity) ────────────────

class LinkedInApplyInput(BaseModel):
    keywords: str
    location: str = "Taiwan"
    remote: bool = False
    job_types: str = ""
    phone: str = ""
    nationality: str = "Taiwanese"
    years_experience: int = 3
    max_applications: int = 5
    max_pages: int = 10
    dry_run: bool = True
    include_external: bool = False
    external_only: bool = False


class LinkedInApplyTool(BaseTool):
    name: str = "linkedin_apply"
    description: str = (
        "Log in to LinkedIn (via a saved session) and auto-apply to 'Easy Apply' "
        "jobs matching a keyword. Args: keywords, location, remote (only remote "
        "jobs), job_types (e.g. 'part-time, contract'; checked per job from the "
        "posting's employment type), phone, years_experience, max_applications, "
        "max_pages, dry_run, include_external (also list external-apply jobs in "
        "external[] / ats_boards for ats_apply — never opened or submitted here), "
        "external_only (list only those: Easy Apply jobs are never opened, and "
        "max_applications counts ATS-supported external jobs). "
        "Pages through /jobs/search-results/?f_AL=true&geoId=… (location is "
        "resolved to a LinkedIn geoId; an unresolvable, blank or worldwide location "
        "warns, and a live run aborts rather than apply in the wrong market), opens each job, walks the Easy "
        "Apply modal (fill → Next/Review → Submit), skips already-applied jobs, "
        "and submits only when dry_run is false (a confirmed 'application was "
        "sent' banner is required)."
    )
    args_schema: type[BaseModel] = LinkedInApplyInput

    def _run(self, keywords: str, location: str = "Taiwan", remote: bool = False,
             job_types: str = "", phone: str = "", nationality: str = "Taiwanese",
             years_experience: int = 3,
             max_applications: int = 5, max_pages: int = 10,
             dry_run: bool = True, include_external: bool = False,
             external_only: bool = False) -> dict:
        try:
            return run_linkedin_apply(
                keywords=keywords, location=location, remote=remote,
                job_types=job_types, phone=phone, nationality=nationality,
                years_experience=years_experience,
                max_applications=max_applications, max_pages=max_pages,
                dry_run=dry_run, include_external=include_external,
                external_only=external_only,
            )
        except Exception as exc:  # noqa: BLE001
            return {"keywords": keywords, "applied": [], "skipped": [],
                    "warnings": [], "error": f"{type(exc).__name__}: {exc}"}
