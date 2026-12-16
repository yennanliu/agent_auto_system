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
  3. For each job card: read title + company; skip if already applied.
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

Scraper policy (per CLAUDE.md): return partial results + a `warnings` list
instead of raising; one bad job must never abort the whole run.

`run_linkedin_apply(...)` is the primary entry point (the flow calls it directly
with an LLM-backed relevance_fn). `LinkedInApplyTool` is a thin BaseTool wrapper
for catalog/agent parity.
"""
import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Callable

from crewai.tools import BaseTool
from pydantic import BaseModel

from src.automation.browser_session import session_state_path
from src.automation.tools.ats_common import first_visible as _first_visible
from src.automation.tools.ats_common import launch_browser
from src.automation.tools.ats_common import noop as _noop

_BASE = "https://www.linkedin.com"
# LinkedIn moved job search to /jobs/search-results/ (Nov 2026, "AI search"
# UI); the old /jobs/search/ now redirects there and drops `location=`.
_SEARCH = _BASE + "/jobs/search-results/"
_JOB_VIEW = _BASE + "/jobs/view/"

# Separators between several search terms in one `keywords` string. "/" is
# deliberately NOT one: it lives inside real terms ("CI/CD", "AI/ML Engineer").
_KEYWORD_SPLIT = re.compile(r"[,，、;；|\n]+")
MAX_SEARCH_TERMS = 8


def split_keywords(keywords) -> list[str]:
    """Split ``keywords`` (a string or a list of strings) into distinct search
    terms: "Forward Deployed Engineer, AI Engineer、FDE" → three terms. Order is
    kept, blanks and case-insensitive duplicates dropped, capped at
    ``MAX_SEARCH_TERMS``."""
    parts = keywords if isinstance(keywords, (list, tuple)) else [keywords or ""]
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for term in _KEYWORD_SPLIT.split(str(part or "")):
            term = " ".join(term.split())
            if term and term.lower() not in seen:
                seen.add(term.lower())
                out.append(term)
    return out[:MAX_SEARCH_TERMS]


def _launch_browser(pw):
    """Launch Chrome the same way the login script does, so the session is
    REPLAYED in the same browser that CREATED it. LinkedIn fingerprints the
    browser: replaying a real-Chrome login inside bundled Chromium — or under a
    hard-coded User-Agent — gets the session rejected (guest / authwall page).
    So: real installed Chrome with its native UA, bundled Chromium as fallback."""
    return launch_browser(pw, headless=False)

# DOM selectors, kept as fallback-in-order lists because LinkedIn A/B-tests its
# hashed class names constantly; the first that matches wins. aria-label and
# text-based locators are the most durable, so they lead where possible.
_EASY_APPLY_SELECTORS = [
    "button.jobs-apply-button",
    "button[aria-label*='Easy Apply']",
    # New job-view UI (Nov 2026): Easy Apply is an <a aria-label="Easy Apply to
    # this job"> link, not a button. Exclude aria-disabled ones (closed jobs).
    "a[aria-label*='Easy Apply']:not([aria-disabled='true'])",
    "button:has-text('Easy Apply')",
]
# LinkedIn migrated the Easy Apply modal to a native <dialog aria-labelledby=
# "dialog-header"> with fully obfuscated class names — it is NOT a div.jobs-easy-
# apply-modal and carries no role="dialog". The native <dialog> comes first; the
# legacy selectors stay as fallbacks for older layouts / A-B buckets.
_MODAL_SELECTOR = (
    "dialog[aria-labelledby='dialog-header'], "
    "div.jobs-easy-apply-modal, [role='dialog']"
)
_SUBMIT_SELECTORS = [
    "button[aria-label*='Submit application']",
    "button:has-text('Submit application')",
]
# Advance-a-step buttons, most-specific first. "Review" precedes "Next" because a
# review page still has a Next-less layout; matching Review first avoids a stall.
_NEXT_SELECTORS = [
    "button[aria-label*='Review your application']",
    "button[aria-label*='Continue to next step']",
    "button:has-text('Review')",
    "button:has-text('Next')",
    "button:has-text('Continue')",
]
_DISMISS_SELECTORS = [
    "button[aria-label='Dismiss']",
    "button[aria-label*='Dismiss']",
    "button[data-test-modal-close-btn]",
]
_DISCARD_SELECTORS = [
    "button[data-control-name='discard_application_confirm_btn']",
    "button:has-text('Discard')",
]
# Post-submit "Your application was sent!" dialog. It offers "Not now" and a
# blue "Update profile" CTA that overwrites the LinkedIn profile from the resume
# — we must NEVER click that. Only "Not now" / the ✕ Dismiss are safe.
_POST_SUBMIT_DISMISS_SELECTORS = [
    "button:has-text('Not now')",
    "button[aria-label='Dismiss']",
    "button[aria-label*='Dismiss']",
    "button[data-test-modal-close-btn]",
]
# Post-submit confirmation banner. Substring match is case-insensitive.
_SUCCESS_TEXTS = ("was sent", "Application sent", "已送出", "應徵已送出")
# LinkedIn caps Easy Apply submissions per day; once hit, clicking Easy Apply
# opens a "You reached today's Easy Apply limit" dialog instead of the form.
# Every further job would fail the same way, so the run stops on it.
_DAILY_LIMIT_TEXT = "Easy Apply limit"
_LIMIT_STATUS = "limit_reached"
_MAX_MODAL_STEPS = 12  # safety valve against a bad screening question looping forever


# ── session / auth ───────────────────────────────────────────────────────────

_LOGIN_URL_MARKERS = ("/login", "/authwall", "/checkpoint", "/uas/login", "/signup")
_AUTHED_SELECTORS = (
    "img.global-nav__me-photo", ".global-nav__me", "a[href*='/feed/']",
    "input.jobs-search-box__text-input", ".jobs-search-results-list",
)


def _looks_logged_out(page) -> bool:
    """Positive login signals beat LinkedIn's ever-present marketing header. We
    only declare "logged out" when an auth wall is actually showing."""
    try:
        if any(m in (page.url or "") for m in _LOGIN_URL_MARKERS):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for sel in _AUTHED_SELECTORS:
            if page.locator(sel).count() > 0:
                return False
    except Exception:  # noqa: BLE001
        pass
    try:
        loc = page.locator("a:has-text('Sign in'), button:has-text('Sign in')")
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


# ── search / listing ─────────────────────────────────────────────────────────

# The search-results page IGNORES the free-text `location=` param — it silently
# reuses the account's last-searched location — so a location must be sent as a
# numeric `geoId`. Resolved via LinkedIn's public geo typeahead; these aliases
# fix shorthand the typeahead gets wrong ("UK" → Ukraine), and the fallback
# table covers common markets when the typeahead is unreachable.
_GEO_ALIASES = {
    "uk": "United Kingdom", "gb": "United Kingdom", "england": "United Kingdom",
    "us": "United States", "usa": "United States", "u.s.": "United States",
    "america": "United States", "tw": "Taiwan", "台灣": "Taiwan", "臺灣": "Taiwan",
    "sg": "Singapore", "jp": "Japan", "日本": "Japan", "hk": "Hong Kong",
    "uae": "United Arab Emirates",
}
_GEO_FALLBACK = {
    "taiwan": "104187078", "taipei": "106907071", "singapore": "102454443", "japan": "101355337",
    "united kingdom": "101165590", "united states": "103644278",
    "hong kong": "103291313", "united arab emirates": "104305776",
    "worldwide": "92000000",
}
_GEO_TYPEAHEAD = (_BASE + "/jobs-guest/api/typeaheadHits?typeaheadType=GEO"
                  "&geoTypes=POPULATED_PLACE,ADMIN_DIVISION_2,MARKET_AREA,COUNTRY_REGION"
                  "&query=")


def _wants_geo(location: str) -> bool:
    """True when the location names a place (not blank / 'remote' / 'anywhere')."""
    loc = (location or "").strip().lower()
    return bool(loc) and loc not in ("remote", "anywhere", "any")


def _resolve_geo_id(location: str, log: Callable = None,
                    warnings: list | None = None) -> tuple[str | None, str]:
    """Map a location string to (geoId, display name). A numeric string is
    taken as a geoId as-is. Returns (None, "") when it can't be resolved — the
    caller then searches without a location filter and warns."""
    log = log or _noop
    loc = (location or "").strip()
    if not _wants_geo(loc):
        return None, ""
    if loc.isdigit():
        return loc, loc
    query = _GEO_ALIASES.get(loc.lower(), loc)
    # Built-in markets skip the network: the guest typeahead rate-limits (429)
    # and can stall up to the timeout on every run for the default "Taiwan".
    gid = _GEO_FALLBACK.get(query.lower())
    if gid:
        return gid, query
    try:
        req = urllib.request.Request(
            _GEO_TYPEAHEAD + urllib.parse.quote(query),
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 — fixed https host
            hits = json.loads(resp.read().decode("utf-8") or "[]")
        if hits and hits[0].get("id"):
            return str(hits[0]["id"]), str(hits[0].get("displayName") or query)
    except Exception as exc:  # noqa: BLE001 — fall back to the static table
        log(f"⚠ geo lookup for '{loc}' failed ({exc})")
    msg = (f"could not resolve location '{loc}' to a LinkedIn geoId; searching "
           "without a location filter (LinkedIn may reuse your last location)")
    if warnings is not None:
        warnings.append(msg)
    log(f"⚠ {msg}")
    return None, ""


# LinkedIn's f_JT job-type codes, keyed by the canonical types of
# ats_common.EMPLOYMENT_TYPES (LinkedIn has no separate "freelance" type, so
# it maps to Contract; "other" has no LinkedIn equivalent).
_JOB_TYPE_CODES = {"full_time": "F", "part_time": "P", "contract": "C",
                   "freelance": "C", "temporary": "T", "internship": "I"}


def job_type_codes(job_types: str | list[str]) -> tuple[str, list[str]]:
    """(f_JT value, entries not understood) from e.g. "part-time, contract"."""
    from src.automation.tools.ats_common import parse_employment_types
    text = ", ".join(job_types) if isinstance(job_types, list) else (job_types or "")
    types, unknown = parse_employment_types(text)
    codes: list[str] = []
    for t in types:
        code = _JOB_TYPE_CODES.get(t)
        if code is None:
            unknown.append(t)
        elif code not in codes:
            codes.append(code)
    return ",".join(codes), unknown


def _search_url(keywords: str, location: str, page_num: int,
                remote: bool = False, geo_id: str | None = None,
                job_types: str = "") -> str:
    from urllib.parse import urlencode
    # f_AL=true is LinkedIn's Easy Apply filter; results paginate by 25.
    params = {"keywords": keywords, "f_AL": "true", "start": (page_num - 1) * 25}
    if geo_id:
        params["geoId"] = geo_id
    if location:
        params["location"] = location  # ignored by the new UI; harmless, kept for logs
    if remote:
        # f_WT workplace-type filter: 1=On-site, 2=Remote, 3=Hybrid.
        params["f_WT"] = "2"
    if job_types:
        # f_JT job-type filter: comma-joined codes, e.g. "P,C" (see job_type_codes).
        params["f_JT"] = job_types
    return f"{_SEARCH}?{urlencode(params)}"


# Job cards: the new search UI marks each card with componentkey=
# "job-card-component-ref-<jobId>" (all classes obfuscated); the legacy layout
# used data-job-id. Both are read so an A/B bucket on either layout works.
_CARD_SELECTOR = "[componentkey^='job-card-component-ref-'], [data-job-id]"
_VERIFIED_SUFFIX = re.compile(r"\s*\((?:Verified job|已驗證職缺)\)\s*$")


# Reads every job card on the page (new componentkey layout + legacy
# data-job-id layout) into {job_id, title, company, applied} rows.
_READ_CARDS_JS = """() => {
    const out = [];
    const seen = new Set();
    const PREFIX = 'job-card-component-ref-';
    const cards = Array.from(document.querySelectorAll(
        "[componentkey^='" + PREFIX + "'], [data-job-id]"));
    for (const card of cards) {
        const ck = card.getAttribute('componentkey') || '';
        const id = (ck.startsWith(PREFIX) ? ck.slice(PREFIX.length)
                    : (card.getAttribute('data-job-id') || '')).trim();
        if (!id || id === '0' || seen.has(id)) continue;
        let title = '', company = '';
        if (ck.startsWith(PREFIX)) {
            // New UI: <p><span>Title (Verified job)</span><span aria-hidden>…</span></p>
            // then <p>Company</p> then <p>Location</p>.
            const ps = Array.from(card.querySelectorAll('p'));
            if (ps[0]) {
                const sr = ps[0].querySelector('span:not([aria-hidden])');
                title = sr ? sr.innerText : ps[0].innerText;
            }
            if (ps[1]) company = ps[1].innerText || '';
        } else {
            const t = card.querySelector(
                ".job-card-list__title, .job-card-list__title--link, "
                + "a.job-card-container__link, [class*='job-card'][class*='title']");
            title = t ? (t.getAttribute('aria-label') || t.innerText || '') : '';
            const c = card.querySelector(
                ".artdeco-entity-lockup__subtitle, "
                + ".job-card-container__primary-description, [class*='subtitle']");
            company = c ? (c.innerText || '') : '';
        }
        const cardText = card.innerText || '';
        seen.add(id);
        out.push({
            job_id: id,
            title: title.trim().slice(0, 200),
            company: company.trim().slice(0, 120),
            applied: /\\bApplied\\b/.test(cardText) || /已應徵/.test(cardText),
        });
    }
    return out;
}"""


def _clean_title(title: str) -> str:
    """Strip the screen-reader '(Verified job)' suffix the new cards append."""
    return _VERIFIED_SUFFIX.sub("", (title or "").strip())


def _collect_page_jobs(page, keywords: str, location: str, page_num: int,
                       log: Callable, warnings: list,
                       remote: bool = False,
                       geo_id: str | None = None,
                       job_types: str = "") -> list[dict] | None:
    """Job cards on a single listing page. Scrolls the results list to trigger
    LinkedIn's lazy load, then reads each card's job id / title / company /
    already-applied flag.

    Returns [{job_id, url, title, company, applied}], deduped by job id — or None
    if the page could not be read (transient load/parse failure). None is
    distinct from []: [] means the page loaded but had no jobs (end of results),
    so the caller stops; None means "try the next page" — a transient blip must
    not look like the end of the listing and abort the whole run."""
    url = _search_url(keywords, location, page_num, remote, geo_id, job_types)
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                warnings.append(f"page {page_num}: failed to load after 3 tries ({exc})")
                log(f"⚠ Page {page_num}: failed to load after 3 attempts ({exc})")
                return None
            log(f"⚠ Page {page_num}: load attempt {attempt + 1} failed, retrying ({exc})")
            page.wait_for_timeout(2000)

    # Scroll the results list so all ~25 cards render.
    prev = -1
    for _ in range(8):
        try:
            count = page.locator(_CARD_SELECTOR).count()
        except Exception:  # noqa: BLE001
            count = 0
        if count == prev:
            break
        prev = count
        try:
            page.evaluate(
                "() => { const l = document.querySelector('.jobs-search-results-list, "
                ".scaffold-layout__list'); if (l) l.scrollBy(0, 1500); "
                "else window.scrollBy(0, 1500); }"
            )
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(900)

    try:
        rows = page.evaluate(_READ_CARDS_JS)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"page {page_num}: could not read job cards ({exc})")
        log(f"⚠ Page {page_num}: could not read job cards ({exc})")
        return None

    # The new UI virtualises off-screen cards: the componentkey shell is in the
    # DOM but its title/company only render once scrolled into view (and may
    # unrender when scrolled away). Scroll each blank card in, re-read, and merge
    # by job id — without this, cards below the fold came back title-less and
    # the relevance gate judged a bare job id.
    rows = rows or []
    for r in rows:
        if r.get("title"):
            continue
        try:
            page.locator(
                f"[componentkey='job-card-component-ref-{r['job_id']}']"
            ).first.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(400)
            fresh = {x["job_id"]: x for x in (page.evaluate(_READ_CARDS_JS) or [])}
        except Exception:  # noqa: BLE001 — keep the id-only row
            continue
        for row in rows:
            f = fresh.get(row["job_id"])
            if f and f.get("title") and not row.get("title"):
                row.update(title=f["title"], company=f.get("company", ""),
                           applied=row.get("applied") or f.get("applied"))

    jobs = []
    for r in rows or []:
        jid = r.get("job_id", "")
        jobs.append({
            "job_id": jid,
            "url": f"{_JOB_VIEW}{jid}/",
            "title": _clean_title(r.get("title", "")) or jid,
            "company": r.get("company", ""),
            "applied": bool(r.get("applied")),
        })
    log(f"Page {page_num}: found {len(jobs)} job(s)")
    return jobs


# ── apply funnel (DOM) ────────────────────────────────────────────────────────

# Each modal page's footer (Submit / Next / Review / Continue) and its form
# fields hydrate over XHR *after* the <dialog> frame appears — and again after
# every Next click — so on a freshly-shown page the action button is routinely
# absent for a few seconds. Poll for it instead of treating a not-yet-loaded
# page as a broken layout (the old code bailed the instant it was missing, which
# stalled the whole funnel right after "Easy Apply" was clicked).
_STEP_READY_TIMEOUT_MS = 15000
_STEP_POLL_MS = 500


def _modal_first_visible(page, selectors: list[str]):
    """Like ``_first_visible`` but only inside the open Easy Apply modal.

    The job page behind the native <dialog> has its own buttons whose text
    contains "Review"/"Next"/"Continue" (and Playwright's is_visible() ignores
    occlusion), so a page-wide ``button:has-text('Review')`` resolved to a
    button *behind* the dialog — every click then timed out with "<dialog>
    intercepts pointer events". Scoping to the modal picks its footer button.
    """
    modal = page.locator(_MODAL_SELECTOR)
    for sel in selectors:
        try:
            loc = modal.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _wait_for_modal_step(page) -> tuple[object | None, object | None]:
    """Poll the open Easy Apply modal until its footer action button appears.
    Returns (submit_locator, next_locator); Submit wins if both are present, and
    both are None only if nothing showed up within the timeout (a genuinely
    empty/broken modal)."""
    for _ in range(max(1, _STEP_READY_TIMEOUT_MS // _STEP_POLL_MS)):
        submit = _modal_first_visible(page, _SUBMIT_SELECTORS)
        if submit is not None:
            return submit, None
        nxt = _modal_first_visible(page, _NEXT_SELECTORS)
        if nxt is not None:
            return None, nxt
        page.wait_for_timeout(_STEP_POLL_MS)
    return None, None


# JS that fills the current Easy Apply modal page with sensible defaults. Empty
# required fields are the ones LinkedIn blocks progress on; we answer them so the
# common flows (contact info, years-of-experience, yes/no eligibility) sail
# through. Values come from the user's `profile`; unknown text fields fall back to
# safe placeholders. React needs native-setter value + input/change events.
_FILL_JS = r"""
(profile) => {
  // Scope to the Easy Apply dialog (native <dialog> today, legacy fallbacks
  // after) so we never touch stray page fields (nav search box, footer, etc).
  const modal = document.querySelector("dialog[aria-labelledby='dialog-header']")
    || document.querySelector("div.jobs-easy-apply-modal, [role='dialog']")
    || document.body;
  const setVal = (el, val) => {
    const proto = el.tagName === 'TEXTAREA'
      ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    setter.call(el, val);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const labelFor = (el) => {
    let txt = '';
    if (el.id) { const l = document.querySelector('label[for="' + el.id + '"]'); if (l) txt = l.innerText; }
    if (!txt) { const g = el.closest("[data-test-form-element], .fb-dash-form-element, .jobs-easy-apply-form-element"); if (g) txt = g.innerText; }
    if (!txt && el.getAttribute('aria-label')) txt = el.getAttribute('aria-label');
    return (txt || '').toLowerCase();
  };
  let filled = 0;

  // ── Resume selection ──────────────────────────────────────────────────
  // LinkedIn's resume step lists saved resumes as radio cards, each showing one
  // file name (e.g. "resume_BE_V17.pdf", "resume_ai_fde.pdf"). It pre-checks
  // one, but we want the most role-relevant resume for THIS job (a backend
  // resume for a backend role, an ai/fde resume for an AI role). We map the job
  // title to a role, then pick the resume whose file name matches that role —
  // matching common abbreviations (BE→backend, FE→frontend, FDE→AI). A generic
  // engineering title, or a role without its own resume, gets the general one
  // (swe / sde / software in the name — e.g. "swe_template.pdf"). With no
  // match at all, LinkedIn's pre-checked default stands.
  (() => {
    const norm = s => ' ' + (s || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').replace(/\s+/g, ' ').trim() + ' ';
    const has = (s, kw) => s.includes(' ' + kw + ' ');
    const title = norm(profile.job_title);
    if (title.trim() === '') return;
    // Each resume radio's OWN file name: climb to the nearest ancestor whose
    // text holds exactly one file name (the card) so we don't grab the whole
    // list. Radios that don't isolate to a single file are ignored.
    const fileName = (r) => {
      let el = r;
      for (let i = 0; i < 6 && el; i++) {
        const txt = el.innerText || '';
        if ((txt.match(/\.(pdf|docx?)\b/gi) || []).length === 1) return txt;
        el = el.parentElement;
      }
      return '';
    };
    const resumes = Array.from(modal.querySelectorAll("input[type='radio']"))
      .map(r => ({ r, name: norm(fileName(r)) }))
      .filter(o => o.name.trim() !== '');
    if (resumes.length < 2) return;  // 0-1 resume: nothing to choose
    // role = title signals; matches a resume whose name carries the role or its
    // common abbreviation. Order matters — first matching role wins.
    const GENERAL = ['swe', 'sde', 'software', 'general'];
    const ROLES = [
      { title: ['backend', 'back end'],                       file: ['backend', 'back end', 'be', 'swe', 'sde'] },
      { title: ['frontend', 'front end'],                     file: ['frontend', 'front end', 'fe'] },
      { title: ['fullstack', 'full stack'],                   file: ['fullstack', 'full stack', 'fs', 'swe', 'sde'] },
      { title: ['ai', 'ml', 'machine learning', 'fde',
                'forward deployed', 'llm', 'data scientist'],  file: ['ai', 'ml', 'fde', 'llm', 'ds'] },
      { title: ['data'],                                      file: ['data', 'de'] },
      { title: ['devops', 'sre', 'platform', 'infrastructure',
                'infra', 'cloud'],                            file: ['devops', 'sre', 'platform', 'infra', 'cloud'] },
      { title: ['mobile', 'ios', 'android'],                  file: ['mobile', 'ios', 'android'] },
      { title: ['embedded', 'firmware'],                      file: ['embedded', 'firmware', 'fw'] },
      // Last: any other engineering title gets the general SWE résumé.
      { title: ['software', 'swe', 'sde', 'developer', 'engineer'], file: GENERAL },
    ];
    const role = ROLES.find(R => R.title.some(kw => has(title, kw)));
    if (!role) return;  // unknown role → keep LinkedIn's default
    // A role with no résumé of its own (no frontend CV) → the general one.
    const pick = resumes.find(o => role.file.some(kw => has(o.name, kw)))
      || resumes.find(o => GENERAL.some(kw => has(o.name, kw)));
    if (pick && !pick.r.checked) { pick.r.click(); filled++; }
  })();

  const yrs = String(profile.years != null ? profile.years : 3);
  modal.querySelectorAll("input[type='text'], input[type='email'], input[type='tel'], input:not([type])").forEach(el => {
    // Refill blanks, our own 'N/A' placeholder, and anything the form flagged
    // invalid — but never clobber a value LinkedIn pre-filled or that's already
    // valid. (A leftover 'N/A' in a numeric field reads as "Invalid input" and
    // used to be skipped on re-fill because it was non-empty, stalling the run.)
    const cur = (el.value || '').trim();
    const invalid = el.getAttribute('aria-invalid') === 'true';
    if (cur && cur !== 'N/A' && !invalid) return;
    const lbl = labelFor(el);
    let v = '';
    if (/phone|mobile|tel/.test(lbl)) v = profile.phone || '';
    else if (/email/.test(lbl)) v = profile.email || '';
    else if (/nationalit|citizen/.test(lbl)) v = profile.nationality || '';
    else if (/salary|compensation|expected pay|desired pay|ctc/.test(lbl)) v = profile.salary || '0';
    else if (/city|location|address|country|region/.test(lbl)) v = profile.location || '';
    // Numeric free-text screening ("How many years of experience with X?",
    // "rate your proficiency", "notice period") — a number, never 'N/A'.
    else if (/how many|how long|years|year|experience|\bexp\b|proficien|rate your|scale of|number of|notice period/.test(lbl)) v = yrs;
    // Any other required free-text: a number is the safest filler — most
    // remaining screening questions are numeric, and it passes length limits.
    else if (el.required) v = yrs;
    if (v) { setVal(el, v); filled++; }
  });

  modal.querySelectorAll("input[type='number']").forEach(el => {
    if (el.value && el.value.trim() && el.getAttribute('aria-invalid') !== 'true') return;
    const lbl = labelFor(el);
    let v;
    if (/year|experience|exp/.test(lbl)) v = String(profile.years != null ? profile.years : 3);
    else if (/salary|rate|compensation|expected/.test(lbl)) v = profile.salary || '0';
    else v = '1';
    setVal(el, v); filled++;
  });

  modal.querySelectorAll('select').forEach(el => {
    const curText = (el.options[el.selectedIndex] || {}).text || '';
    if (el.value && !/select an option|^\s*$/i.test(curText)) return;
    const opts = Array.from(el.options).filter(o => o.value && !/select an option/i.test(o.text));
    if (!opts.length) return;
    const lbl = labelFor(el);
    let choice;
    // Country-like fields never take the Yes/No→opts[0] fallback: guessing an
    // arbitrary country as someone's nationality is worse than leaving it (a
    // required unmatched field just stalls → the job is skipped, not mis-answered).
    let isCountryLike = false;
    if (/nationalit|citizen/.test(lbl) && profile.nationality) {
      isCountryLike = true;
      const want = profile.nationality.toLowerCase();
      // "Taiwanese" nationality maps to a "Taiwan" country option and vice versa.
      choice = opts.find(o => { const t = o.text.toLowerCase();
        return t.includes(want) || (/taiwan/.test(want) && /taiwan/.test(t)); });
    } else if (/country|location|region/.test(lbl) && profile.location) {
      isCountryLike = true;
      const want = profile.location.toLowerCase();
      choice = opts.find(o => o.text.toLowerCase().includes(want));
    }
    if (!choice && !isCountryLike) {
      const wantNo = /sponsor|require sponsorship/.test(lbl);
      choice = opts.find(o => new RegExp(wantNo ? '^\\s*no' : '^\\s*yes', 'i').test(o.text)) || opts[0];
    }
    if (!choice) return;  // no confident match for a country-like field — leave default
    el.value = choice.value;
    el.dispatchEvent(new Event('change', { bubbles: true }));
    filled++;
  });

  const optText = (r) => {
    let t = '';
    if (r.id) { const l = document.querySelector('label[for="' + r.id + '"]'); if (l) t = l.innerText; }
    return (t || r.value || '').trim().toLowerCase();
  };
  const seen = new Set();
  modal.querySelectorAll("input[type='radio']").forEach(el => {
    const name = el.name || '';
    if (seen.has(name)) return;
    seen.add(name);
    // Filter by name in JS — a CSS [name='..'] selector throws if the name has
    // special characters (LinkedIn uses urn:-style dynamic names).
    const group = Array.from(modal.querySelectorAll("input[type='radio']")).filter(r => r.name === name);
    if (group.some(r => r.checked)) return;
    // Mirror the <select> heuristic: default to "No" for sponsorship questions,
    // "Yes" otherwise. The question text comes from the field container, not the
    // option's own Yes/No label.
    const container = el.closest("[data-test-form-element], .fb-dash-form-element, .jobs-easy-apply-form-element, fieldset");
    const q = (container ? container.innerText : '').toLowerCase();
    const wantNo = /sponsor|require sponsorship/.test(q);
    const pick = group.find(r => new RegExp(wantNo ? '^no' : '^yes').test(optText(r))) || group[0];
    if (pick) { pick.click(); filled++; }
  });

  modal.querySelectorAll("textarea").forEach(el => {
    if ((el.value && el.value.trim()) || !el.required) return;
    setVal(el, 'Please see my LinkedIn profile and resume for details.');
    filled++;
  });

  modal.querySelectorAll("input[type='checkbox']").forEach(el => {
    if (el.required && !el.checked) { el.click(); filled++; }
  });

  return filled;
}
"""


def _hit_daily_limit(page) -> bool:
    """True when LinkedIn is *showing* its daily Easy Apply limit dialog. Only a
    visible match counts: a hidden template copy of the text must not stop the
    run. Any match may be the visible one, so check each (not just .first)."""
    try:
        loc = page.get_by_text(_DAILY_LIMIT_TEXT, exact=False)
        return any(loc.nth(i).is_visible() for i in range(min(loc.count(), 5)))
    except Exception:  # noqa: BLE001
        return False


def _limit_entry(page, entry: dict) -> dict:
    """Close the limit dialog (only 'Got it' / Dismiss) and mark the entry."""
    for sel in ("button:has-text('Got it')", "button[aria-label='Dismiss']"):
        btn = _first_visible(page, [sel])
        if btn is not None:
            try:
                btn.click(timeout=3000)
                break
            except Exception:  # noqa: BLE001
                pass
    entry.update(status=_LIMIT_STATUS, submitted=False,
                 reason="LinkedIn daily Easy Apply limit reached")
    return entry


def _has_form_error(page) -> bool:
    for sel in (".artdeco-inline-feedback--error",
                "[data-test-form-element-error-messages]",
                ".fb-dash-form-element__error-field"):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _dismiss_and_discard(page, log: Callable) -> None:
    """Close the Easy Apply modal and discard any draft (dry-run / error path)."""
    x = _first_visible(page, _DISMISS_SELECTORS)
    if x is not None:
        try:
            x.click(timeout=4000)
            page.wait_for_timeout(700)
        except Exception:  # noqa: BLE001
            pass
    discard = _first_visible(page, _DISCARD_SELECTORS)
    if discard is not None:
        try:
            discard.click(timeout=4000)
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass


def _dismiss_post_submit(page, log: Callable) -> None:
    """After a confirmed submit, close the "Your application was sent!" dialog via
    "Not now" / ✕ only. We NEVER click its "Update profile" CTA — that overwrites
    the user's LinkedIn profile from the resume. Best-effort; safe if absent."""
    btn = _first_visible(page, _POST_SUBMIT_DISMISS_SELECTORS)
    if btn is not None:
        try:
            btn.click(timeout=4000)
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass


def _apply_to_job(page, job: dict, profile: dict, dry_run: bool,
                  log: Callable, warnings: list) -> dict:
    """Drive the Easy Apply funnel for a single job. Returns a result entry. The
    final Submit is skipped in dry-run. Success is ONLY a confirmed "application
    was sent" banner — a click alone is never trusted."""
    entry = {"job_id": job["job_id"], "url": job["url"],
             "title": job["title"], "company": job["company"]}
    # Give the form-fill the job title so it can pick the most role-relevant
    # saved resume (e.g. a backend resume for a backend role).
    fill_profile = {**profile, "job_title": job.get("title", "")}

    page.goto(job["url"], wait_until="domcontentloaded", timeout=30000)

    # The job detail pane (which holds the Easy Apply button) hydrates after the
    # initial load, so poll for a few seconds before concluding it's absent —
    # a fixed short wait made this a flaky false "no Easy Apply button".
    apply_btn = None
    for _ in range(10):
        page.wait_for_timeout(600)
        apply_btn = _first_visible(page, _EASY_APPLY_SELECTORS)
        if apply_btn is not None:
            break
    if apply_btn is None:
        # No Easy Apply button: either already applied or an off-site apply.
        already = False
        try:
            already = page.get_by_text("Applied", exact=False).count() > 0
        except Exception:  # noqa: BLE001
            pass
        entry.update(
            status="skipped", submitted=False,
            reason="already applied" if already
            else "no Easy Apply button (external apply or job closed)")
        return entry

    try:
        apply_btn.click(timeout=6000)
    except Exception as exc:  # noqa: BLE001
        entry.update(status="failed", submitted=False,
                     reason=f"could not click Easy Apply ({exc})")
        return entry

    # Wait for the modal to open. LinkedIn fetches it over XHR, so it can take
    # several seconds — be patient rather than declaring a false "didn't open".
    modal = None
    for _ in range(20):
        modal = _first_visible(page, [_MODAL_SELECTOR])
        if modal is not None:
            break
        page.wait_for_timeout(500)
    if modal is None:
        entry.update(status="failed", submitted=False,
                     reason="Easy Apply modal did not open")
        return entry

    try:
        error_retries = 0
        for _step in range(_MAX_MODAL_STEPS):
            # Wait for this page's footer button to hydrate (see _wait_for_modal_
            # step). A missing button here means the modal never loaded, not that
            # the layout is unexpected.
            submit, nxt = _wait_for_modal_step(page)
            if submit is None and nxt is None:
                if _hit_daily_limit(page):
                    return _limit_entry(page, entry)
                entry.update(status="failed", submitted=False,
                             reason="modal page did not load (no Next/Review/Submit "
                                    f"button after {_STEP_READY_TIMEOUT_MS // 1000}s)")
                return entry

            # Fill this page's fields with defaults now that it has rendered, then
            # give React a beat to settle before reading/clicking the button.
            try:
                page.evaluate(_FILL_JS, fill_profile)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{job['job_id']}: form-fill error ({exc})")
            page.wait_for_timeout(800)

            # Re-resolve after filling: it can enable a previously-disabled button
            # or reveal a Submit on the final page.
            submit = _modal_first_visible(page, _SUBMIT_SELECTORS)
            if submit is not None:
                if dry_run:
                    entry.update(status="prepared", submitted=False, reason="dry_run")
                    log(f"✓ {job['job_id']}: application prepared (dry-run, NOT sent)")
                    return entry
                submit.click(timeout=8000)
                applied = False
                for _ in range(16):
                    for txt in _SUCCESS_TEXTS:
                        try:
                            # A visible banner only — count() alone would match
                            # hidden/off-screen template text and false-positive.
                            if page.get_by_text(txt, exact=False).first.is_visible():
                                applied = True
                                break
                        except Exception:  # noqa: BLE001
                            pass
                    if applied:
                        break
                    page.wait_for_timeout(500)
                if applied:
                    entry.update(status="submitted", submitted=True,
                                 confirmation="LinkedIn confirmed 'application was sent'")
                    log(f"✓ {job['job_id']}: Easy Apply submitted AND confirmed")
                    # Close the confirmation dialog via "Not now"/✕ — never its
                    # "Update profile" CTA (which rewrites the profile).
                    _dismiss_post_submit(page, log)
                else:
                    entry.update(status="unconfirmed", submitted=False,
                                 reason="clicked Submit but no confirmation banner")
                    log(f"⚠ {job['job_id']}: submit unconfirmed — NOT counting as applied")
                return entry

            # Advance a step. Prefer a freshly-resolved Next (fill may have
            # re-rendered the footer); fall back to the one the poll found.
            nxt = _modal_first_visible(page, _NEXT_SELECTORS) or nxt
            if nxt is None:
                entry.update(status="failed", submitted=False,
                             reason="no Next/Review/Submit button (unexpected modal layout)")
                return entry
            nxt.click(timeout=8000)
            page.wait_for_timeout(1500)  # let the next page begin its XHR load
            if _has_form_error(page):
                # The page didn't advance — a field failed validation (e.g. a
                # numeric screening question). Don't skip outright: loop back so
                # the next iteration re-fills (our fill overwrites invalid values
                # with a number) and retries Next. Only give up after a few tries.
                error_retries += 1
                if error_retries > 3:
                    entry.update(status="skipped", submitted=False,
                                 reason="required screening question we couldn't answer")
                    log(f"↷ {job['job_id']}: unanswerable required question — skipping")
                    return entry
                log(f"⚠ {job['job_id']}: validation error — re-answering "
                    f"(attempt {error_retries})")

        entry.update(status="failed", submitted=False,
                     reason=f"did not reach Submit within {_MAX_MODAL_STEPS} steps")
        return entry
    finally:
        # Always clean up an open/draft modal so it doesn't block the next job —
        # including the exception path, where status was never set (None). Only a
        # confirmed submit leaves nothing to discard.
        if entry.get("status") != "submitted":
            _dismiss_and_discard(page, log)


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
    relevance_fn: Callable[[str, str], tuple[bool, str]] | None = None,
    log: Callable[[str], None] | None = None,
    state_path: str | None = None,
) -> dict:
    """Load the saved LinkedIn session and auto-apply to Easy Apply jobs matching
    a keyword.

    ``max_applications`` is the number of jobs to actually apply to (prepare, in
    dry-run); the scanner auto-advances through listing pages — skipping jobs
    already applied to or filtered out — until it reaches that target or runs out
    of new jobs (up to ``max_pages``). Several search terms (see
    ``split_keywords``) are scanned one after another, each up to ``max_pages``,
    sharing the de-dup set and the application budget. See the module docstring."""
    from playwright.sync_api import sync_playwright

    log = log or _noop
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

    if not (state_path and os.path.exists(state_path)):
        return {**base, "error": (
            f"No saved LinkedIn session at '{state_path}'. Run "
            "`uv run python scripts/linkedin_login.py` once to log in and save it."
        )}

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
            elif not dry_run and _wants_geo(location):
                # Without a geoId LinkedIn reuses the account's last location, so
                # a live run would submit applications in the wrong market.
                return {**base, "warnings": warnings[:50], "error": (
                    f"Could not resolve location '{location}' to a LinkedIn geoId; "
                    "refusing to submit applications in an unknown market. Use a "
                    "country/city name LinkedIn recognises, or pass a numeric geoId."
                )}
            first_url = _search_url(terms[0], location, 1, remote, geo_id, jt_codes)
            log(f"Opening {first_url}")
            page.goto(first_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            if _looks_logged_out(page):
                return {**base, "error": (
                    "Not logged in to LinkedIn. The saved session may have "
                    "expired — re-run `uv run python scripts/linkedin_login.py`."
                )}
            log("✓ Authenticated with LinkedIn")

            applied: list[dict] = []
            skipped: list[dict] = []
            seen: set[str] = set()
            scanned = 0
            filtered = 0
            limit_hit = False
            pages_scanned = 0
            # Seeded with every term so a term the budget never reached reads 0,
            # not absent.
            per_term: dict[str, int] = dict.fromkeys(terms, 0)

            for t_idx, term in enumerate(terms, 1):
                if len(applied) >= max_applications or limit_hit:
                    break
                if len(terms) > 1:
                    log(f"🔎 Search term {t_idx}/{len(terms)}: '{term}'")
                scanned_before = scanned
                page_num = 1
                prev_ids: set[str] = set()

                while len(applied) < max_applications and page_num <= max_pages:
                    jobs = _collect_page_jobs(page, term, location, page_num,
                                              log, warnings, remote, geo_id, jt_codes)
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
                        if len(applied) >= max_applications:
                            break
                        scanned += 1
                        jid = job["job_id"]
                        log(f"[{len(applied)}/{max_applications} applied | scan #{scanned}] "
                            f"{jid} — {job['title'][:60]}")
                        try:
                            if job["applied"]:
                                job.update(status="skipped", reason="already applied")
                                log(f"↷ {jid}: already applied — next")
                                skipped.append(job)
                                continue

                            # Second gate: LLM relevance. Fail open — a raising judge
                            # must never silently drop a good job.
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
                            page.wait_for_timeout(2500)  # human-like pause between jobs
                        except Exception as exc:  # noqa: BLE001 — one bad job never stops the run
                            job.update(status="failed",
                                       reason=f"{type(exc).__name__}: {exc}")
                            log(f"✗ {jid}: {type(exc).__name__}: {exc}")
                            skipped.append(job)

                    if limit_hit:
                        break
                    page_num += 1
                per_term[term] = scanned - scanned_before

            warnings_out = warnings[:50]
            if scanned == 0:
                return {**base, "jobs_found": 0, "warnings": warnings_out,
                        "summary": f"No Easy Apply jobs found for '{keywords_label}'."}

            submitted_n = sum(1 for e in applied if e.get("submitted"))
            verb = "prepared (dry-run)" if dry_run else "submitted & confirmed"
            summary = (
                f"'{keywords_label}': {scanned} job(s) scanned across "
                f"{pages_scanned} page(s), {len(applied)} {verb}, "
                f"{len(skipped)} skipped"
            )
            summary += f" ({filtered} filtered by task_filter)." if filtered else "."
            if limit_hit:
                summary += " Stopped early: LinkedIn's daily Easy Apply limit was reached."
            return {
                **base,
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


class LinkedInApplyTool(BaseTool):
    name: str = "linkedin_apply"
    description: str = (
        "Log in to LinkedIn (via a saved session) and auto-apply to 'Easy Apply' "
        "jobs matching a keyword. Args: keywords, location, remote (only remote "
        "jobs), job_types (e.g. 'part-time, contract'; LinkedIn f_JT), phone, years_experience, max_applications, max_pages, dry_run. "
        "Pages through /jobs/search-results/?f_AL=true&geoId=… (location is "
        "resolved to a LinkedIn geoId; an unresolvable location warns, and a "
        "live run aborts rather than apply in the wrong market), opens each job, walks the Easy "
        "Apply modal (fill → Next/Review → Submit), skips already-applied jobs, "
        "and submits only when dry_run is false (a confirmed 'application was "
        "sent' banner is required)."
    )
    args_schema: type[BaseModel] = LinkedInApplyInput

    def _run(self, keywords: str, location: str = "Taiwan", remote: bool = False,
             job_types: str = "", phone: str = "", nationality: str = "Taiwanese",
             years_experience: int = 3,
             max_applications: int = 5, max_pages: int = 10,
             dry_run: bool = True) -> dict:
        try:
            return run_linkedin_apply(
                keywords=keywords, location=location, remote=remote,
                job_types=job_types, phone=phone, nationality=nationality,
                years_experience=years_experience,
                max_applications=max_applications, max_pages=max_pages,
                dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            return {"keywords": keywords, "applied": [], "skipped": [],
                    "warnings": [], "error": f"{type(exc).__name__}: {exc}"}
