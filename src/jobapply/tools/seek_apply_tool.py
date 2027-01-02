"""
Seek / JobStreet **Quick Apply** — one adapter for every market on Seek's
platform (Seek AU / NZ, JobStreet SG / MY / PH / ID).

What is known from the public, logged-out side (checked live, Nov 2026):

  * Search: ``{base}/api/jobsearch/v5/search`` (JSON, no login) — reused from
    ``ats_sources.seek_search``. Job pages, search pages and ``/job/<id>/apply``
    are behind a Cloudflare challenge for plain HTTP clients.
  * Job details: Seek's GraphQL ``jobDetails`` query answers a plain GET with no
    login and no challenge. It says whether the job is a **link-out** (apply on
    the employer's own site: ``isLinkOut``), whether it is expired, and lists the
    employer's screening questions (``products.questionnaire.questions`` —
    labels only; their options are only shown inside the wizard). Job ids are
    one namespace across every market, so ``seek:<id>`` is the ledger key.

What needs the user's own logged-in account (NOT verified live — there is no
Seek session on the machine this was built on; see doc/seek_apply.md):

  * the Quick Apply wizard at ``{base}/job/<id>/apply``: choose documents
    (résumé / cover letter) → answer employer questions → update profile →
    review → submit → success. Its selectors and step markers are all kept in
    the ``_STEP_*`` / ``_*_SELECTORS`` tables below, and the walker treats any
    page it can't classify as "skip this job with a warning", never a guess.

Funnel per run (deterministic; the LLM only judges relevance and answers
required questions from the candidate's own background):

  1. search each keyword on the chosen market (``max_pages`` pages of 50),
     keep jobs whose title matches a keyword phrase;
  2. skip jobs in the ledger (applied / pending), then the optional relevance
     gate (fail-open);
  3. fetch the job's details over GraphQL (no browser): expired → skip;
     link-out → off-site routing (step 5); a screening question the shared
     rules refuse to guess (``rule_answer == "__skip__"``) → skip before any
     browser opens;
  4. Quick Apply in the browser with the saved session: documents → questions
     (read from the page, planned with the shared ``ats_common`` planner plus
     Seek's own guard rules; any unanswered required question skips the job) →
     profile → review. ``dry_run`` stops at review. Otherwise the ledger marks
     the job "pending" immediately before Submit, and only the success page
     turns it into "applied" — an unconfirmed submit stays "pending" and is
     never resent;
  5. link-out jobs: an ATS job link in the ad, or the page Seek's apply link
     lands on, is routed through ``ats_router.detect_ats``. Supported-ATS jobs
     are handed to ``ats_apply_fn`` (the flow wires ``run_ats_apply``, whose
     ledger is keyed by the ATS's canonical job id) with the remaining budget;
     everything else is a manual lead.

Returns partial results + ``warnings``; never raises out of ``run_seek_apply``.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from urllib.parse import urlparse

from crewai.tools import BaseTool
from pydantic import BaseModel

from src.jobapply.core.funnel import Tally
from src.jobapply.tools.ats_common import (
    expand_keywords,
    first_visible,
    ledger_claim,
    ledger_entry_blocks,
    load_ledger,
    match_title,
    noop,
    off_loop,
    split_list,
    with_job_location,
)
from src.jobapply.tools.ats_router import detect_ats
from src.jobapply.tools.ats_sources import SEEK_SITES, seek_search

# ── markets ──────────────────────────────────────────────────────────────────

# site code → (ats_sources.SEEK_SITES key, browser_session name). Seek AU / NZ
# and JobStreet are separate logins (separate cookie domains), so each family
# has its own saved session.
SITES: dict[str, tuple[str, str]] = {
    "au": ("seek_au", "seek"),
    "nz": ("seek_nz", "seek"),
    "sg": ("jobstreet_sg", "jobstreet"),
    "my": ("jobstreet_my", "jobstreet"),
    "ph": ("jobstreet_ph", "jobstreet"),
    "id": ("jobstreet_id", "jobstreet"),
}
_SITE_ALIASES = {"australia": "au", "seek_au": "au", "new zealand": "nz", "seek_nz": "nz",
                 "singapore": "sg", "jobstreet_sg": "sg", "malaysia": "my", "jobstreet_my": "my",
                 "philippines": "ph", "jobstreet_ph": "ph", "indonesia": "id", "jobstreet_id": "id"}
SESSION_STATE = {  # session name → (env var, default storage_state path)
    "seek": ("SEEK_STORAGE_STATE", "data/seek_state.json"),
    "jobstreet": ("JOBSTREET_STORAGE_STATE", "data/jobstreet_state.json"),
}

from src.jobapply.tools.seek_wizard import (  # noqa: E402, F401, I001 — moved out; re-exported
    LOGIN_SCRIPT,
    STOP_STATUSES,
    SessionError,
    _ALREADY_APPLIED,
    _CHALLENGE_MARKERS,
    _CLOSED,
    _ERROR_SELECTORS,
    _LOGIN_HOSTS,
    _LOGIN_PATHS,
    _MAX_STEPS,
    _STAR,
    _STEP_HEADINGS,
    _STEP_PATHS,
    _clean_label,
    _group_label,
    _headings,
    _label_text,
    _optional,
    _page_text,
    _personalise,
    _required,
    classify_step,
    form_errors,
    read_questions,
    walk_wizard,
)
# Shared by every seek_apply run and market; keys are "seek:<job id>".
DEFAULT_LEDGER_PATH = "data/seek_applied.json"
_MAX_SEARCHES = 5     # undocumented API: keep the footprint small (as ats_sources)
_MAX_PAGES = 10


def resolve_site(site: str) -> str | None:
    """"AU" / "Australia" / "jobstreet_sg" → "au" / "sg"; None when unknown."""
    key = re.sub(r"[\s-]+", "_", (site or "au").strip().lower())
    key = _SITE_ALIASES.get(key.replace("_", " "), _SITE_ALIASES.get(key, key))
    return key if key in SITES else None


def site_info(site: str) -> dict:
    """Everything the run needs to know about one market."""
    source, session = SITES[site]
    base, site_key, label, country = SEEK_SITES[source]
    env, default = SESSION_STATE[session]
    return {"site": site, "source": source, "base": base, "site_key": site_key, "label": label,
            "country": country, "session": session, "state_env": env, "state_default": default}


def ledger_key(job_id: str) -> str:
    return f"seek:{job_id}"

from src.jobapply.tools.seek_answers import (  # noqa: E402, F401, I001 — moved out; re-exported
    _JOB_DETAILS_QUERY,
    _NOTICE_Q,
    _RIGHT_TO_WORK,
    _SALARY_Q,
    _SPONSOR_OPT,
    _YES_NO,
    _amount_k,
    _authorized_country,
    fetch_job_details,
    offsite_ats_url,
    parse_job_details,
    plan_seek_questions,
    prescreen,
    salary_option,
    seek_rule,
)


# ── Playwright driver (needs a live, logged-in session — not unit-tested) ────

_CONTINUE_SELECTORS = [
    "button[data-testid='continue-button']",
    "button[data-automation='continue-button']",
    "button:has-text('Continue')",
    "button:has-text('Next')",
]
_SUBMIT_SELECTORS = [
    "button[data-testid='review-submit-application']",
    "button[data-automation='submit-application']",
    "button:has-text('Submit application')",
    "button:has-text('Submit')",
]
_SUCCESS_URL_PARTS = ("/apply/success", "/apply/confirmation", "/apply/submitted")
_SUCCESS_TEXTS = ("Your application has been sent", "Application sent", "application was submitted",
                  "Lamaran Anda telah dikirim")
_READY_SELECTORS = ", ".join(["h1", "h2", "form", "button:has-text('Continue')",
                              "button:has-text('Submit')"])
# Fills one planned answer. key = "<control>|<attr>=<value>"; value is a str,
# or a list for a checkbox group. Uses the native setter + input/change events
# so React picks the value up.
_FILL_JS = r"""
([key, value]) => {
  const [ctrl, ident] = key.split('|');
  const eq = ident.indexOf('=');
  const attr = ident.slice(0, eq), val = ident.slice(eq + 1);
  const byAttr = (sel) => Array.from(document.querySelectorAll(sel))
      .filter(e => e.getAttribute(attr) === val);
  const labelOf = (el) => {
    let t = '';
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = l.innerText; }
    if (!t) { const p = el.closest('label'); if (p) t = p.innerText; }
    return (t || el.value || '').replace(/\s+/g, ' ').trim().toLowerCase();
  };
  const want = (Array.isArray(value) ? value : [value]).map(v => String(v).replace(/\s+/g, ' ').trim().toLowerCase());
  if (ctrl === 'select') {
    const el = byAttr('select')[0]; if (!el) return false;
    const opt = Array.from(el.options).find(o => o.text.replace(/\s+/g, ' ').trim().toLowerCase() === want[0]);
    if (!opt) return false;
    el.value = opt.value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  }
  if (ctrl === 'radio' || ctrl === 'checkbox') {
    const group = byAttr("input[type='" + ctrl + "']"); if (!group.length) return false;
    let hit = 0;
    for (const el of group) {
      const on = want.includes(labelOf(el)) || (group.length === 1 && want.length === 1);
      if (on !== el.checked && (on || ctrl === 'checkbox')) el.click();
      if (on) hit++;
    }
    return hit > 0;
  }
  const el = byAttr('input, textarea')[0]; if (!el) return false;
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, String(value));
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  el.dispatchEvent(new Event('blur', { bubbles: true }));
  return true;
}
"""
# Documents step: résumé (keep Seek's pre-selected one, or pick a saved one by
# name) and cover letter ("Write a cover letter" + text, or "Don't include").
_DOCUMENTS_JS = r"""
([resumeName, coverText]) => {
  const notes = [];
  const lab = (el) => {
    let t = '';
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = l.innerText; }
    if (!t) { const p = el.closest('label'); if (p) t = p.innerText; }
    return (t || '').replace(/\s+/g, ' ').trim();
  };
  const radios = Array.from(document.querySelectorAll("input[type='radio']"));
  const pick = (re) => radios.find(r => re.test(lab(r)));
  if (resumeName) {
    const sel = pick(/select.*r[eé]sum[eé]|choose.*r[eé]sum[eé]/i); if (sel && !sel.checked) sel.click();
    const box = Array.from(document.querySelectorAll('select')).find(s =>
        Array.from(s.options).some(o => o.text.toLowerCase().includes(resumeName.toLowerCase())));
    if (box) {
      const o = Array.from(box.options).find(o => o.text.toLowerCase().includes(resumeName.toLowerCase()));
      box.value = o.value; box.dispatchEvent(new Event('change', { bubbles: true }));
      notes.push('résumé: ' + o.text.trim());
    } else { notes.push("résumé '" + resumeName + "' not found — Seek's default kept"); }
  }
  // Seek keeps uploads and pre-selects the latest: a résumé tailored to another job
  // (job_resumes.FILE_TAG) is swapped for the first of the candidate's own.
  const other = o => /resume[_ ]ref\w+/i.test(o.text);
  for (const s of document.querySelectorAll('select')) {
    const cur = s.options[s.selectedIndex];
    if (!cur || !other(cur)) continue;
    const own = Array.from(s.options).find(o => o.value && !o.disabled && !other(o) && /\.(pdf|docx?|rtf|txt)\b/i.test(o.text));
    if (own) {
      s.value = own.value; s.dispatchEvent(new Event('change', { bubbles: true }));
      notes.push('résumé: ' + own.text.trim());
    } else { notes.push("⚠ the only saved résumé is one tailored to another job"); }
  }
  if (coverText) {
    const w = pick(/write.*cover letter/i);
    if (w) {
      if (!w.checked) w.click();
      notes.push('cover letter: written (' + coverText.length + ' chars)');
      return {notes, needText: true};
    }
    notes.push("no 'Write a cover letter' option — cover letter not added");
  } else {
    const none = pick(/don.?t include.*cover letter|no cover letter/i);
    if (none && !none.checked) { none.click(); notes.push('cover letter: none'); }
  }
  return {notes, needText: false};
}
"""


class PlaywrightWizard:
    """The browser half of ``walk_wizard`` on a logged-in Seek page."""

    def __init__(self, page, base: str):
        self.page, self.base = page, base

    @property
    def browser_type(self):
        return self.page.context.browser.browser_type

    def open(self, job: dict) -> None:
        self.page.goto(f"{self.base}/job/{job['job_id']}/apply", wait_until="domcontentloaded",
                       timeout=45000)

    def snapshot(self) -> tuple[str, str]:
        page = self.page
        try:
            page.wait_for_selector(_READY_SELECTORS, timeout=15000)
        except Exception:  # noqa: BLE001 — classify_step reports what it sees
            pass
        page.wait_for_timeout(1200)  # let the step's fields hydrate
        for _ in range(15):  # a Cloudflare check often clears by itself in a headed Chrome
            html = page.content()
            if not any(m in html[:5000] for m in _CHALLENGE_MARKERS):
                break
            page.wait_for_timeout(2000)
        return page.url, page.content()

    def choose_documents(self, *, resume_name: str, cover_letter: str) -> list[str]:
        out = self.page.evaluate(_DOCUMENTS_JS, [resume_name or "", cover_letter or ""]) or {}
        if out.get("needText"):
            self.page.wait_for_timeout(600)
            box = first_visible(self.page, ["textarea[name*='cover' i]", "textarea[id*='cover' i]", "textarea"])
            if box is not None:
                box.fill(cover_letter[:5000], timeout=8000)
            else:
                out.setdefault("notes", []).append("cover-letter text box not found")
        return out.get("notes") or []

    def upload_resume(self, path: str) -> bool:
        """Upload a résumé file and wait until the page lists it. UNVERIFIED against
        a logged-in session; on False the saved résumé chosen before stands."""
        page, name = self.page, os.path.basename(path)
        radios = page.locator("input[type='radio']")
        try:
            before = [i for i in range(radios.count()) if radios.nth(i).is_checked()]
        except Exception:  # noqa: BLE001
            return False
        try:
            option = page.get_by_label(re.compile(r"upload.*r[eé]sum[eé]", re.I)).first
            if option.count() and option.get_attribute("type") == "radio":
                option.check(timeout=5000, force=True)
                page.wait_for_timeout(500)
            files = page.locator("input[type='file']")
            for i in range(files.count()):
                about = files.nth(i).evaluate(
                    "e => [e.id, e.name, e.getAttribute('aria-label')].join(' ')") or ""
                if "cover" in about.lower():
                    continue
                files.nth(i).set_input_files(path, timeout=8000)
                page.get_by_text(name, exact=False).first.wait_for(state="visible", timeout=20000)
                return True
        except Exception:  # noqa: BLE001
            pass
        for i in before:            # back to the saved résumé
            try:
                radios.nth(i).check(timeout=3000, force=True)
            except Exception:  # noqa: BLE001
                pass
        return False

    def fill(self, answers: list[dict]) -> None:
        for a in answers:
            if not self.page.evaluate(_FILL_JS, [a["field"], a["value"]]):
                raise RuntimeError(f"could not fill '{a['label'][:60]}'")
            self.page.wait_for_timeout(150)

    def click(self, what: str) -> bool:
        btn = first_visible(self.page, _SUBMIT_SELECTORS if what == "submit" else _CONTINUE_SELECTORS)
        if btn is None:
            return False
        btn.click(timeout=8000)
        self.page.wait_for_timeout(1500)
        return True

    def wait_success(self) -> bool:
        for _ in range(30):
            try:
                if any(p in (self.page.url or "") for p in _SUCCESS_URL_PARTS):
                    return True
                for txt in _SUCCESS_TEXTS:
                    if self.page.get_by_text(txt, exact=False).first.is_visible():
                        return True
            except Exception:  # noqa: BLE001
                pass
            self.page.wait_for_timeout(500)
        return False

    def resolve_link_out(self, job: dict) -> str:
        """Where Seek's apply link for a link-out job lands (a GET; nothing is
        filled in). "" when it stays on Seek."""
        page = self.page
        try:
            with page.context.expect_page(timeout=8000) as pop:
                page.goto(f"{self.base}/job/{job['job_id']}/apply", wait_until="domcontentloaded",
                          timeout=30000)
            target = pop.value
        except Exception:  # noqa: BLE001 — no new tab: the redirect happened here
            target = page
        try:
            for _ in range(10):
                if not _is_seek_host(target.url):
                    return target.url
                target.wait_for_timeout(800)
            return ""
        finally:
            if target is not page:
                try:
                    target.close()
                except Exception:  # noqa: BLE001
                    pass


def _is_seek_host(url: str) -> bool:
    host = urlparse(url or "").netloc.lower()
    return not host or host.endswith(("seek.com", "seek.com.au", "seek.co.nz", "jobstreet.com",
                                      "jobstreet.co.id", "jobsdb.com", "cloudflare.com"))


_LOGGED_OUT_SELECTORS = ["a[href*='/oauth/login']", "a[data-automation='sign in']",
                         "a:has-text('Sign in')", "button:has-text('Sign in')"]


def looks_logged_out(page) -> bool:
    """True when Seek shows a sign-in page or a visible "Sign in" link (the
    logged-in header shows the account menu instead). UNVERIFIED selectors —
    the wizard's own redirect to sign-in (step ``login``) is the backstop."""
    try:
        u = urlparse(page.url or "")
        if any(h in u.netloc for h in _LOGIN_HOSTS) or any(p in u.path for p in _LOGIN_PATHS):
            return True
    except Exception:  # noqa: BLE001
        pass
    return first_visible(page, _LOGGED_OUT_SELECTORS) is not None


# ── orchestration ────────────────────────────────────────────────────────────

def _search(client, info: dict, keywords: list[str], location: str, max_pages: int,
            log: Callable, warnings: list) -> list[dict]:
    """Every distinct job the market's search returns for the keywords whose
    title matches a keyword phrase (ROLE_ALIASES expanded)."""
    terms = expand_keywords(keywords)[:_MAX_SEARCHES] or [""]
    if len(expand_keywords(keywords)) > _MAX_SEARCHES:
        warnings.append(f"searched only the first {_MAX_SEARCHES} keyword phrases")
    jobs: list[dict] = []
    seen: set[str] = set()
    for term in terms:
        for page_no in range(1, max_pages + 1):
            try:
                found = seek_search(client, info["source"], term, location, page_no)
            except Exception as exc:  # noqa: BLE001 — one failed page never sinks the run
                warnings.append(f"search '{term}' page {page_no}: {exc}")
                log(f"⚠ search '{term}' page {page_no} failed ({exc})")
                break
            new = [j for j in found if j["job_id"] not in seen]
            for j in new:
                seen.add(j["job_id"])
                if match_title(j["title"], j["location"], keywords, []):
                    jobs.append(j)
            if len(found) < 50 or not new:
                break
    log(f"{info['label']}: {len(seen)} listing(s) found, {len(jobs)} with a matching title")
    return jobs


def _state_path(info: dict, state_path: str | None) -> str:
    return state_path or os.getenv(info["state_env"], info["state_default"])


def run_seek_apply(
    *,
    keywords: str,
    site: str = "au",
    location: str = "",
    profile: dict | None = None,
    max_applications: int = 5,
    max_pages: int = 3,
    cover_letter: str = "",
    resume_name: str = "",
    dry_run: bool = True,
    relevance_fn: Callable[[str, str], tuple[bool, str]] | None = None,
    answer_fn: Callable[[str, str, list[str], dict], str] | None = None,
    ats_apply_fn: Callable[..., dict] | None = None,
    log: Callable[[str], None] | None = None,
    state_path: str | None = None,
    ledger_path: str | None = None,
    client=None,
    wizard_factory: Callable[[], object] | None = None,
    resumes=None,
) -> dict:
    """Search one Seek / JobStreet market and Quick Apply to up to
    ``max_applications`` matching jobs (see the module docstring).

    ``profile`` is ``ats_common.build_profile(...)`` output (it answers the
    employer questions). ``wizard_factory`` returns a driver for
    ``walk_wizard`` and is called lazily — at most once — the first time a job
    needs the browser; it defaults to a headed Chrome with the saved session.
    ``ats_apply_fn(boards=..., max_applications=...)`` applies to link-out jobs
    on a supported ATS; without it they are listed as manual leads.
    ``resumes`` (``job_resumes.JobResumes``) uploads a résumé rewritten for each job
    instead of the one saved on the account."""
    import httpx

    log = log or noop
    relevance_fn = relevance_fn or (lambda _t, _m: (True, ""))
    code = resolve_site(site)
    kw_list = split_list(keywords)
    base = {"keywords": keywords, "site": site, "location": location, "dry_run": dry_run,
            "applied": [], "skipped": [], "manual": [], "warnings": []}
    if code is None:
        return {**base, "error": f"Unknown site '{site}' — use one of: {', '.join(SITES)}"}
    if not kw_list:
        return {**base, "error": "No keywords given — an empty Seek search matches every job."}
    info = site_info(code)
    base["site"] = code
    state = _state_path(info, state_path)
    if wizard_factory is None and not os.path.exists(state):
        return {**base, "error": (
            f"No saved {info['label'].split()[0]} session at '{state}'. Run "
            f"`{LOGIN_SCRIPT} --site {code}` once to log in and save it.")}
    ledger_path = ledger_path or os.getenv("SEEK_LEDGER", DEFAULT_LEDGER_PATH)
    max_applications = max(1, min(int(max_applications), 200))
    max_pages = max(1, min(int(max_pages), _MAX_PAGES))
    profile = dict(profile or {})
    warnings: list[str] = []

    owns_client = client is None
    client = client or httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")})
    pw_box: dict = {}

    def _wizard():
        if "error" in pw_box:
            raise SessionError(pw_box["error"])
        if "wizard" not in pw_box:
            try:
                pw_box["wizard"] = (wizard_factory or (lambda: _open_browser(pw_box, info, state, log)))()
            except Exception as exc:  # noqa: BLE001 — opened once; every later job would fail too
                pw_box["error"] = str(exc) if isinstance(exc, SessionError) else f"{type(exc).__name__}: {exc}"
                raise SessionError(pw_box["error"]) from exc
        return pw_box["wizard"]

    try:
        log(f"Searching {info['label']} for: {', '.join(kw_list)}"
            + (f" in '{location}'" if location else ""))
        candidates = _search(client, info, kw_list, location, max_pages, log, warnings)
        ledger = load_ledger(ledger_path)
        tally = Tally(log, dry_run=dry_run, call=off_loop)
        applied, skipped = tally.applied, tally.skipped
        manual: list[dict] = []
        pending: list[dict] = []
        routed: list[dict] = []
        stop = ""

        for job in candidates:
            if len(applied) + len(pending) >= max_applications or stop:
                break
            jid = job["job_id"]
            key = ledger_key(jid)
            tally.scanned += 1
            log(f"[{len(applied)}/{max_applications} applied | scan #{tally.scanned}] {jid} — {job['title'][:60]}")
            try:
                prior = ledger.get(key)
                claimed = isinstance(prior, dict) and prior.get("status") == "claimed"
                if prior is not None and not claimed and ledger_entry_blocks(prior):
                    is_pending = isinstance(prior, dict) and prior.get("status") == "pending"
                    tally.skip({**job}, jid, (
                        "submitted on an earlier run but never confirmed (ledger) — check Seek → "
                        "Applied jobs; remove it from the ledger to retry") if is_pending
                        else "already applied (ledger)",
                        note="earlier submission unconfirmed" if is_pending else "already applied")
                    continue

                meta = f"Company: {job['company']}\nLocation: {job['location']}" \
                       + (f"\nSummary: {job['teaser']}" if job.get("teaser") else "")
                if not tally.relevant(relevance_fn, {**job}, jid, job["title"], meta):
                    continue

                try:
                    details = fetch_job_details(client, info["base"], jid)
                except Exception as exc:  # noqa: BLE001 — the wizard can still tell
                    details = None
                    warnings.append(f"{jid}: job details unavailable ({exc})")
                if details is not None:
                    job["company"] = job["company"] or details["company"]
                    job["employer_questions"] = details["questions"]
                    if details["expired"]:
                        tally.skip({**job}, jid, "job expired", note="expired")
                        continue
                    if details["link_out"]:
                        target = offsite_ats_url(details["content"])
                        if not target:
                            try:
                                target = _wizard().resolve_link_out(job)
                            except Exception as exc:  # noqa: BLE001
                                warnings.append(f"{jid}: could not follow the link-out ({exc})")
                        _route_offsite(job, target, routed, manual, log)
                        continue

                job_profile = with_job_location(profile, job["location"], job["company"])
                refused = prescreen((details or {}).get("questions") or [], job_profile)
                if refused:
                    tally.skip({**job}, jid, "employer question we won't guess: "
                               + "; ".join(r[:70] for r in refused[:3]),
                               note=f"{len(refused)} question(s) we won't guess", unanswered=refused)
                    continue

                def _plan(questions, _job=job, _profile=job_profile):
                    ask = (lambda label, kind, options: answer_fn(label, kind, options, _job)) if answer_fn else None
                    return plan_seek_questions(questions, _profile, info["country"], ask)

                with ledger_claim(ledger_path, key, job, dry_run=dry_run) as claim:
                    if not claim:
                        tally.skip({**job}, jid, "already applied (ledger, another run)",
                                   note="applied / being applied by another run")
                        continue
                    submitted_clicked = {"v": False}

                    def _on_submit(_claim=claim, _flag=submitted_clicked):
                        _flag["v"] = _claim.submitting()  # "pending" on disk before the click
                        return _flag["v"]

                    tailored = {}
                    if resumes is not None:
                        def _resume(_job=job, _jd=(details or {}).get("content") or ""):
                            return resumes.pdf(_job, _jd, _wizard().browser_type)
                        tailored = {"resume_file": _resume}
                    entry = walk_wizard(_wizard(), job, _plan, cover_letter=cover_letter,
                                        resume_name=resume_name, dry_run=dry_run,
                                        on_submit=None if dry_run else _on_submit, log=log,
                                        **tailored)
                    entry["employer_questions"] = job.get("employer_questions", [])
                    status = entry.get("status")
                    if status in ("prepared", "submitted"):
                        applied.append(entry)
                        if entry.get("submitted"):
                            claim.confirmed()
                            ledger[key] = {"status": "applied"}
                        log(f"✓ {jid}: {'submitted AND confirmed' if entry.get('submitted') else 'prepared (dry-run, NOT sent)'}")
                    elif status == "unconfirmed":
                        pending.append(entry)
                        skipped.append(entry)
                        ledger[key] = {"status": "pending"}
                        log(f"⚠ {jid}: submit unconfirmed — ledgered as pending, never resent")
                    else:
                        skipped.append(entry)
                        log(f"↷ {jid}: {entry.get('reason', status)}")
                        if entry.get("unknown_step"):
                            warnings.append(f"{jid}: {entry['reason']}")
                        if status in STOP_STATUSES:
                            stop = entry["reason"]
                    if not dry_run and submitted_clicked["v"] and status != "submitted":
                        ledger[key] = {"status": "pending"}  # claim stays "pending" on disk too
            except SessionError as exc:
                stop = str(exc)
                skipped.append({**job, "status": "failed", "reason": f"browser session unavailable: {exc}"})
            except Exception as exc:  # noqa: BLE001 — one bad job never stops the run
                tally.failed({**job}, jid, exc)

        if stop:
            warnings.append(f"run stopped early: {stop}")
            log(f"⛔ {stop}")

        ats_result = None
        remaining = max_applications - len(applied) - len(pending)
        if routed and ats_apply_fn is not None and remaining > 0 and not stop:
            urls = [r["ats_url"] for r in routed]
            log(f"Handing {len(urls)} link-out job(s) on a supported ATS to ATS Apply "
                f"(budget {remaining})...")
            try:
                ats_result = ats_apply_fn(boards=", ".join(urls), max_applications=remaining)
            except Exception as exc:  # noqa: BLE001
                ats_result = {"error": f"{type(exc).__name__}: {exc}"}
            if ats_result.get("error"):
                warnings.append(f"ATS Apply on link-out jobs: {ats_result['error']}")
                manual.extend(_manual_from_routed(routed, "ATS Apply could not run: " + ats_result["error"]))
            else:
                applied.extend({**e, "via": "ats_apply"} for e in ats_result.get("applied") or [])
                skipped.extend({**e, "via": "ats_apply"} for e in ats_result.get("skipped") or [])
                manual.extend({**e, "via": "ats_apply"} for e in ats_result.get("manual") or [])
                warnings.extend(f"ats_apply: {w}" for w in (ats_result.get("warnings") or [])[:10])
        elif routed:
            why = ("run stopped early" if stop else "application budget used up" if remaining <= 0
                   else "ATS routing is off")
            manual.extend(_manual_from_routed(routed, why))

        scanned = tally.scanned
        summary = (f"{info['label']} '{keywords}': {len(candidates)} matching job(s), {scanned} scanned, "
                   f"{len(applied)} {tally.verb}, {len(skipped)} skipped")
        if pending:
            summary += f", {len(pending)} submitted but unconfirmed (check Seek → Applied jobs)"
        if manual:
            summary += f", {len(manual)} listed for manual apply"
        summary += tally.filtered_note()
        if stop:
            summary += f" Stopped early: {stop}."
        return {
            "summary": summary,
            "jobs_found": len(candidates),
            "scanned": scanned,
            **tally.counts(),
            "manual_count": len(manual),
            "unconfirmed_count": len(pending),
            "routed_to_ats": len(routed),
            **base,
            "applied": applied,
            "skipped": skipped,
            "manual": manual[:100],
            "warnings": warnings[:50],
            **({"stopped": stop} if stop else {}),
        }
    except Exception as exc:  # noqa: BLE001 — partial results, never raise
        return {**base, "warnings": warnings[:50], "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if owns_client:
            client.close()
        _close_browser(pw_box)


def _route_offsite(job: dict, target: str, routed: list, manual: list, log: Callable) -> None:
    ref = detect_ats(target) if target else None
    if ref is not None and ref.supported and ref.job_id:
        routed.append({**job, "ats_url": target, "ats": f"{ref.platform}:{ref.company}/{ref.job_id}"})
        log(f"→ {job['job_id']}: applies on {ref.platform} ({target}) — routed to ATS Apply")
        return
    where = f"on {ref.platform}" if ref is not None else "on the employer's site"
    manual.append({**job, "status": "manual", "apply_url": target or job["url"],
                   "reason": f"applies {where} (Seek link-out) — not a supported ATS job link; open apply_url"})
    log(f"→ {job['job_id']}: applies off-site {where} — manual lead")


def _manual_from_routed(routed: list[dict], why: str) -> list[dict]:
    return [{**r, "status": "manual", "apply_url": r["ats_url"],
             "reason": f"applies on {r['ats'].split(':')[0]} — {why}; run ATS Apply with boards={r['ats_url']}"}
            for r in routed]


def _open_browser(box: dict, info: dict, state: str, log: Callable):  # pragma: no cover - real browser
    """Headed real Chrome with the saved session (Seek sits behind Cloudflare;
    headless is challenged), checked for a live login on the market's home."""
    from playwright.sync_api import sync_playwright

    from src.jobapply.tools.ats_common import launch_browser
    box["pw"] = sync_playwright().start()
    box["browser"] = launch_browser(box["pw"], headless=os.getenv("SEEK_HEADLESS", "0") == "1")
    ctx = box["browser"].new_context(storage_state=state, locale="en-US",
                                     viewport={"width": 1366, "height": 900})
    page = ctx.new_page()
    page.goto(info["base"] + "/", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    if looks_logged_out(page):
        raise SessionError(f"Not logged in to {info['label'].split()[0]} — the saved session may have "
                           f"expired; re-run `{LOGIN_SCRIPT} --site {info['site']}`")
    log(f"✓ Authenticated with {info['label']}")
    return PlaywrightWizard(page, info["base"])


def _close_browser(box: dict) -> None:
    for key, closer in (("browser", lambda b: b.close()), ("pw", lambda p: p.stop())):
        if key in box:
            try:
                closer(box[key])
            except Exception:  # noqa: BLE001
                pass


# ── BaseTool wrapper (no LLM gates; catalog/agent parity) ─────────────────────

class SeekApplyInput(BaseModel):
    keywords: str
    site: str = "au"
    location: str = ""
    max_applications: int = 5
    cover_letter: str = ""
    dry_run: bool = True


class SeekApplyTool(BaseTool):
    name: str = "seek_apply"
    description: str = (
        "Quick Apply to Seek (AU/NZ) or JobStreet (SG/MY/PH/ID) jobs with the user's saved "
        "login. Args: keywords (comma-separated), site (au|nz|sg|my|ph|id), location, "
        "max_applications, cover_letter, dry_run. Skips jobs already applied to, link-out jobs "
        "and jobs with an employer question it can't answer; submits only when dry_run is false "
        "and counts a job as applied only when Seek shows its success page."
    )
    args_schema: type[BaseModel] = SeekApplyInput

    def _run(self, keywords: str, site: str = "au", location: str = "", max_applications: int = 5,
             cover_letter: str = "", dry_run: bool = True) -> dict:
        try:
            return run_seek_apply(keywords=keywords, site=site, location=location,
                                  max_applications=max_applications, cover_letter=cover_letter,
                                  dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001
            return {"keywords": keywords, "applied": [], "skipped": [], "manual": [],
                    "warnings": [], "error": f"{type(exc).__name__}: {exc}"}
