"""The LinkedIn Easy Apply funnel (DOM): open the modal, fill each step, submit or
discard, and recognise the daily limit.
"""
import os
from collections.abc import Callable

from src.jobapply.tools.ats_common import first_visible as _first_visible
from src.jobapply.tools.linkedin_postings import fetch_description
from src.jobapply.tools.linkedin_session import _open, _stop_if_refused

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


# Forms that don't open, back to back, before the run gives up. In past runs the
# first such failure was never followed by a success (up to 29 wasted job pages).
_MODAL_NOT_OPEN = "Easy Apply modal did not open"


MAX_UNOPENED_FORMS = 5


_MAX_MODAL_STEPS = 12  # safety valve against a bad screening question looping forever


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
    const cards = Array.from(modal.querySelectorAll("input[type='radio']"))
      .map(r => ({ r, name: norm(fileName(r)) }))
      .filter(o => o.name.trim() !== '');
    const choose = o => { if (o && !o.r.checked) { o.r.click(); filled++; } };
    // This job's tailored résumé, uploaded a moment ago.
    if (profile.resume_file) {
      const mine = cards.find(o => o.name.includes(norm(profile.resume_file)));
      if (mine) { choose(mine); return; }
    }
    // LinkedIn keeps uploads, and pre-checks the latest one: a résumé tailored to
    // another job (job_resumes.FILE_TAG) must never go to this one.
    const isOther = o => / resume ref\w+ pdf /.test(o.name);
    const resumes = cards.filter(o => !isOther(o));
    const stuck = cards.some(o => o.r.checked && isOther(o));
    if (!stuck && (resumes.length < 2 || title.trim() === '')) return;  // nothing to choose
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
    const general = resumes.find(o => GENERAL.some(kw => has(o.name, kw)));
    if (!role) {  // unknown role → keep LinkedIn's default, unless it is another job's
      if (stuck) choose(general || resumes[0]);
      return;
    }
    // A role with no résumé of its own (no frontend CV) → the general one.
    const pick = resumes.find(o => role.file.some(kw => has(o.name, kw)))
      || general || (stuck ? resumes[0] : null);
    choose(pick);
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


# The open job page's description: the block under its "About the job" heading, or
# the older layouts' containers. "" when neither is there.
_DESCRIPTION_JS = r"""
() => {
  const text = el => (el && el.innerText || '').trim();
  for (const sel of ['#job-details', '.jobs-description__content', '.jobs-description']) {
    const t = text(document.querySelector(sel));
    if (t.length > 200) return t;
  }
  const head = Array.from(document.querySelectorAll('h1, h2, h3, h4'))
    .find(h => /^about the job$/i.test(text(h)));
  for (let el = head && head.parentElement, i = 0; el && i < 5; el = el.parentElement, i++) {
    if (el === document.body || el.tagName === 'MAIN') break;
    const t = text(el);
    if (t.length > 200) return t;
  }
  return '';
}
"""

_UPLOAD_TIMEOUT_MS = 20000


def _read_description(page) -> str:
    try:
        return str(page.evaluate(_DESCRIPTION_JS) or "")
    except Exception:  # noqa: BLE001 — the posting API is the fallback
        return ""


def _resume_input(page):
    """The modal page's résumé file input (usually hidden behind an "Upload
    resume" button), or None. Cover-letter uploads are left alone."""
    try:
        inputs = page.locator(_MODAL_SELECTOR).locator("input[type='file']")
        for i in range(inputs.count()):
            box = inputs.nth(i)
            about = box.evaluate(
                "e => [e.id, e.name, e.getAttribute('aria-label'), "
                "...Array.from(e.labels || []).map(l => l.innerText)].join(' ')") or ""
            if "cover" not in about.lower():
                return box
    except Exception:  # noqa: BLE001
        pass
    return None


def _upload_tailored(page, box, path: str) -> bool:
    """Upload ``path`` and wait until the modal lists it. False on any failure."""
    name = os.path.basename(path)
    try:
        box.set_input_files(path, timeout=8000)
        shown = page.locator(_MODAL_SELECTOR).get_by_text(name, exact=False).first
        shown.wait_for(state="visible", timeout=_UPLOAD_TIMEOUT_MS)
        return True
    except Exception:  # noqa: BLE001
        return False


def _tailor_step(page, box, job: dict, jd: str, resumes, dry_run: bool,
                 log: Callable, warnings: list) -> dict:
    """Make this job's résumé and upload it. Returns the entry fields to report. A
    dry run makes the file but doesn't upload it: LinkedIn keeps every upload."""
    jid = job["job_id"]
    path = resumes.pdf(job, jd or fetch_description(page, jid, log),
                       page.context.browser.browser_type)
    if not path:
        return {"resume_tailored": False}
    if dry_run:
        log(f"  · {jid}: tailored résumé made, not uploaded (dry run): {path}")
    elif not _upload_tailored(page, box, path):
        warnings.append(f"{jid}: the tailored résumé could not be uploaded; used a saved one")
        log(f"⚠ {jid}: tailored résumé not uploaded — using a saved one")
        return {"resume_tailored": False}
    else:
        log(f"  · {jid}: tailored résumé uploaded")
    return {"resume_tailored": True, "resume_file": path}


def _apply_to_job(page, job: dict, profile: dict, dry_run: bool,
                  log: Callable, warnings: list, resumes=None) -> dict:
    """Drive the Easy Apply funnel for a single job. Returns a result entry. The
    final Submit is skipped in dry-run. Success is ONLY a confirmed "application
    was sent" banner — a click alone is never trusted."""
    entry = {"job_id": job["job_id"], "url": job["url"],
             "title": job["title"], "company": job["company"]}
    # Give the form-fill the job title so it can pick the most role-relevant
    # saved resume (e.g. a backend resume for a backend role).
    fill_profile = {**profile, "job_title": job.get("title", "")}

    _open(page, job["url"], log)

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
        _stop_if_refused(page)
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

    jd = _read_description(page) if resumes is not None else ""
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
        _stop_if_refused(page)
        if _hit_daily_limit(page):
            return _limit_entry(page, entry)
        entry.update(status="failed", submitted=False, reason=_MODAL_NOT_OPEN)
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

            box = _resume_input(page) if resumes is not None and "resume_tailored" not in entry else None
            if box is not None:
                entry.update(_tailor_step(page, box, job, jd, resumes, dry_run, log, warnings))
                if entry["resume_tailored"] and not dry_run:
                    fill_profile["resume_file"] = os.path.basename(entry["resume_file"])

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


def _note_dropped_filters(page, jt_codes: str, remote: bool, log: Callable,
                          warnings: list) -> None:
    """Say once when LinkedIn's search UI dropped f_JT / f_WT from the URL it
    landed on (the new UI keeps only keywords/geoId). Job types are enforced per
    posting anyway; the remote filter is then NOT enforced, which is a warning."""
    try:
        landed = page.url or ""
    except Exception:  # noqa: BLE001
        return
    if "/jobs/search" not in landed:
        return
    if jt_codes and "f_JT=" not in landed:
        log("ℹ LinkedIn's search dropped the f_JT job-type filter; checking each "
            "job's employment type from its posting instead")
    if remote and "f_WT=" not in landed:
        msg = ("LinkedIn's search dropped the f_WT remote filter; results may "
               "include on-site / hybrid jobs")
        warnings.append(msg)
        log(f"⚠ {msg}")
