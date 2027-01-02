"""Easy Apply's form questions: read them off the open page, answer them with the
shared rules, and remember the jobs whose questions nobody can answer yet.

Nothing here is guessed. A required question the rules, the run's inputs and the
candidate's saved answers don't cover stays unanswered, and the job is skipped with
the question in its ``unanswered`` list (``scripts/unanswered_questions.py``).
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Callable

from src.jobapply.core.asked import asked_text, saved_answer
from src.jobapply.core.geo import countries_in
from src.jobapply.core.options import _currency, _period, match_option, pay_option, yes_no
from src.jobapply.core.planning import Question, answer_question, to_option
from src.jobapply.core.profile import (
    build_profile,
    parse_amount,
    standard_for_label,
    standard_value,
    with_job_location,
)
from src.jobapply.core.rules import _SPOKEN, _spoken_key, rule_answer
from src.jobapply.tools import tw104_pacing as _shared

# ── the page's questions, and filling them (JS) ──────────────────────────────

_MODAL_JS = r"""
  const modal = document.querySelector("dialog[aria-labelledby='dialog-header']")
    || document.querySelector("div.jobs-easy-apply-modal, [role='dialog']");
  const text = el => ((el && (el.innerText || el.textContent)) || '').trim();
"""

# Every visible field of the open page, tagged with data-aas-q so it can be filled
# by key. The résumé cards (radios beside one file name) are not questions.
_READ_JS = r"""() => {""" + _MODAL_JS + r"""
  if (!modal) return { signature: '', heading: '', fields: [] };
  const ERR = ".artdeco-inline-feedback--error, [data-test-form-element-error-messages], "
    + ".fb-dash-form-element__error-field, [role='alert']";
  const shown = el => !!(el && el.getClientRects().length);
  const byIds = ids => (ids || '').split(/\s+/).filter(Boolean)
    .map(id => text(document.getElementById(id))).filter(Boolean).join(' ');
  // LinkedIn prints a label twice (once for screen readers) and may add "Required".
  const clean = t => Array.from(new Set((t || '').split('\n').map(s => s.trim())
    .filter(s => s && !/^required$/i.test(s)))).join(' ').trim();
  const ownLabel = el => {
    const l = el.labels && el.labels.length ? text(el.labels[0]) : '';
    return l || byIds(el.getAttribute('aria-labelledby')) || el.getAttribute('aria-label') || '';
  };
  const starred = t => /\*\s*$|\(required\)|\nrequired\s*$/i.test(t || '');
  const errorOf = el => {
    const own = byIds(el.getAttribute('aria-errormessage'));
    if (own) return own;
    for (let p = el.parentElement, i = 0; p && p !== modal && i < 5; p = p.parentElement, i++) {
      const err = Array.from(p.querySelectorAll(ERR)).find(e => shown(e) && text(e));
      if (err) return text(err);
      if (p.querySelectorAll('input, select, textarea').length > 1 && el.type !== 'radio'
          && el.type !== 'checkbox') break;
    }
    return '';
  };
  const fields = [];
  let n = 0;
  const add = (els, f) => {
    const key = 'q' + n++;
    els.forEach(e => e.setAttribute('data-aas-q', key));
    fields.push({ key, error: errorOf(els[0]),
      invalid: els.some(e => e.getAttribute('aria-invalid') === 'true'), ...f });
  };
  modal.querySelectorAll('[data-aas-q]').forEach(e => e.removeAttribute('data-aas-q'));

  const SKIP = ['hidden', 'file', 'radio', 'checkbox', 'submit', 'button', 'image', 'reset'];
  modal.querySelectorAll('input, textarea').forEach(el => {
    if (SKIP.includes(el.type) || !shown(el) || el.disabled) return;
    const raw = ownLabel(el);
    add([el], { label: clean(raw) || el.placeholder || '', kind: 'text', options: [],
      value: (el.value || '').trim(),
      required: el.required || el.getAttribute('aria-required') === 'true' || starred(raw),
      numeric: el.type === 'number' || /numeric/i.test(el.id || ''),
      combo: el.getAttribute('role') === 'combobox' });
  });
  modal.querySelectorAll('select').forEach(el => {
    if (!shown(el) || el.disabled) return;
    const raw = ownLabel(el), cur = el.options[el.selectedIndex];
    const real = o => o && o.value && !/^\s*(select an option|please select|選択|請選擇)/i.test(o.text);
    add([el], { label: clean(raw), kind: 'select',
      options: Array.from(el.options).filter(real).map(o => o.text.trim()),
      value: real(cur) ? cur.text.trim() : '',
      required: el.required || el.getAttribute('aria-required') === 'true' || starred(raw) });
  });

  // Radios and checkboxes come in groups: one name, or one fieldset / radiogroup.
  const BOX = "fieldset, [role='radiogroup'], [role='group']";
  const optionText = el => clean(ownLabel(el)) || el.value || '';
  const groups = new Map();
  modal.querySelectorAll("input[type='radio'], input[type='checkbox']").forEach(el => {
    if (el.disabled || !(shown(el) || shown(el.labels && el.labels[0]))) return;
    const id = (el.type === 'radio' && el.name) ? 'n:' + el.name : (el.closest(BOX) || el);
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(el);
  });
  groups.forEach(els => {
    const radio = els[0].type === 'radio';
    const fileCard = els.some(el => {
      for (let p = el, i = 0; p && p !== modal && i < 6; p = p.parentElement, i++)
        if ((text(p).match(/\.(pdf|docx?)\b/gi) || []).length === 1) return true;
      return false;
    });
    if (radio && fileCard) return;
    const options = els.map(optionText);
    const box = els[0].closest(BOX);
    let raw = box ? (text(box.querySelector('legend')) || byIds(box.getAttribute('aria-labelledby'))
      || box.getAttribute('aria-label') || '') : '';
    if (!raw && (radio || els.length > 1)) {
      // The nearest ancestor that says more than the options do.
      for (let p = els[0].parentElement, i = 0; p && p !== modal && i < 6; p = p.parentElement, i++) {
        if (!els.every(e => p.contains(e))) continue;
        raw = text(p).split('\n').filter(s => s.trim() && !options.includes(s.trim())).join('\n');
        if (raw) break;
      }
    }
    const single = !radio && els.length === 1;
    if (single) raw = [raw, options[0]].filter(Boolean).join('\n');
    add(els, { label: clean(raw), kind: radio ? 'select' : single ? 'agree' : 'multiselect',
      options: single ? [] : options,
      value: els.filter(e => e.checked).map(optionText).join(', '),
      required: els.some(e => e.required || e.getAttribute('aria-required') === 'true')
        || !!(box && box.getAttribute('aria-required') === 'true') || starred(raw) });
  });

  const bar = modal.querySelector("progress, [role='progressbar']");
  const heads = Array.from(modal.querySelectorAll('h1, h2, h3, h4')).filter(shown).map(text);
  return { fields, heading: heads[heads.length - 1] || '',
    signature: JSON.stringify([heads, fields.map(f => f.label),
      bar ? (bar.getAttribute('aria-valuenow') || bar.getAttribute('value') || bar.value || '') : '']) };
}"""

# [key, value] → true when the field took it. ``value`` is option text for a choice
# (a list for several), true for a consent box.
_SET_JS = r"""([key, value]) => {""" + _MODAL_JS + r"""
  const els = Array.from((modal || document).querySelectorAll('[data-aas-q="' + key + '"]'));
  if (!els.length) return false;
  const el = els[0];
  const fire = (...names) => names.forEach(n => el.dispatchEvent(new Event(n, { bubbles: true })));
  const label = e => text(e.labels && e.labels[0]) || e.getAttribute('aria-label') || e.value || '';
  const same = (a, b) => a.split('\n').map(s => s.trim()).includes(b) || a.replace(/\s+/g, ' ').trim() === b;
  if (el.tagName === 'SELECT') {
    const o = Array.from(el.options).find(x => x.text.trim() === value);
    if (!o) return false;
    el.value = o.value; fire('input', 'change');
    return el.value === o.value;
  }
  if (el.type === 'radio' || el.type === 'checkbox') {
    if (value === true) { if (!el.checked) el.click(); return el.checked; }
    const want = Array.isArray(value) ? value : [value];
    const hits = els.filter(e => want.some(w => same(label(e), w)));
    hits.forEach(e => { if (!e.checked) e.click(); });
    return hits.length === want.length && hits.every(e => e.checked);
  }
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  fire('input', 'change', 'blur');
  return el.value === value;
}"""


def read_form(page) -> dict:
    """The open page: ``{signature, heading, fields}``."""
    return page.evaluate(_READ_JS)


def _pick_suggestion(page, key: str, value: str) -> bool:
    """A typeahead ("City") only accepts one of the suggestions it shows."""
    box = page.locator(f'[data-aas-q="{key}"]').first
    try:
        box.fill(value, timeout=4000)
        options = page.locator("[role='option']:visible")
        options.first.wait_for(state="visible", timeout=5000)
        texts = [options.nth(i).inner_text() for i in range(min(options.count(), 10))]
        first = value.split(",")[0].strip().lower()
        hit = next((i for i, t in enumerate(texts) if first in t.lower()), None)
        if hit is None:
            return False
        options.nth(hit).click(timeout=4000)
        return True
    except Exception:  # noqa: BLE001 — reported as unanswered by the caller
        return False


def fill_form(page, fields: list[dict], answers: list[dict]) -> list[str]:
    """Put the answers in. Returns the labels of required fields that refused one."""
    by_key = {f["key"]: f for f in fields}
    refused = []
    for a in answers:
        f = by_key[a["field"]]
        ok = (_pick_suggestion(page, f["key"], a["value"]) if f.get("combo")
              else page.evaluate(_SET_JS, [f["key"], a["value"]]))
        if not ok and f["required"]:
            refused.append(f["label"])
    return refused


# ── answering (pure) ─────────────────────────────────────────────────────────

_CJK_LANGUAGES = {"japanese": r"日本語|日文|日語|\bjlpt\b", "english": r"英語|英文",
                  "chinese": r"中国語|中文|華語|國語", "korean": r"韓国語|韓文|韓語"}
_LANGUAGE_Q = re.compile(r"language|speak|fluen|proficien|conversational|native|business[- ]level|level|"
                         r"\bread\b|\bwrit|years|jlpt|語|文", re.I)
_RIGHTS_Q = re.compile(r"sponsor|\bvisa\b|work permit|right to work|authori[sz]ed to work|"
                       r"(legally|eligible).{0,30}\bwork\b|work authori[sz]ation|ビザ|在留資格|簽證", re.I)
_PAY_Q = re.compile(r"salary|compensation|\bpay\b|\bctc\b|remuneration|年収|給与|薪", re.I)
_PAST_PAY_Q = re.compile(r"current|last|previous|present|most recent|現在|現年収", re.I)
_LOCAL_CURRENCY = {"japan": "jpy", "singapore": "sgd", "taiwan": "twd", "united states": "usd",
                   "united kingdom": "gbp", "switzerland": "chf",
                   **dict.fromkeys(("ireland", "germany", "netherlands", "france", "spain"), "eur")}
_NUMBER_ERROR = re.compile(r"number|numeric|decimal|digit|数字|數字", re.I)
_CONTACT = (("phone", r"^(mobile |cell )?(phone|telephone)( number)?$|^mobile( number)?$"),
            ("email", r"^e-?mail( address)?$"),
            ("location", r"^(your )?(current )?(location|city)( \(city\))?$"))
_NONE_OPTION = re.compile(r"\s*(none|no\b.*|not at all|n/?a|なし|無|不會)\s*", re.I)


def candidate_profile(*, phone: str = "", nationality: str = "", years_experience=3,
                      languages: str = "", current_location: str = "",
                      authorized_countries: str = "", job_location: str = "") -> dict:
    """The shared answer profile from this run's inputs. A citizen may work at home
    and nowhere else unless ``authorized_countries`` says so."""
    home = ", ".join(sorted(countries_in(nationality))).title()
    profile = build_profile(
        first_name="", last_name="", email="", phone=phone,
        current_location=current_location or home, years_experience=years_experience,
        languages=languages, citizen_countries=home, authorized_countries=authorized_countries,
        work_authorized=False, needs_sponsorship=True)
    return {**with_job_location(profile, job_location), "nationality": (nationality or "").strip()}


def _languages_in(label: str) -> set[str]:
    named = {k for k, words in _SPOKEN.items()
             if any(re.search(rf"\b{re.escape(w)}\b", label, re.I) for w in words)}
    return named | {k for k, pat in _CJK_LANGUAGES.items() if re.search(pat, label, re.I)}


def _foreign_language(label: str, profile: dict) -> bool | None:
    """Is this about how well the candidate knows a language they don't speak?
    None when it can't be told: no ``languages`` were given for this run."""
    named = _languages_in(label)
    if not named or not _LANGUAGE_Q.search(label):
        return False
    have = {_spoken_key(x) for x in re.split(r"[,、;]", profile.get("languages") or "") if x.strip()}
    if not have:
        return None
    return not (named & have) if re.search(r"\bor\b", label, re.I) else not named <= have


def _as_number(value: str, label: str) -> str | None:
    """A saved answer as the bare number a numeric field takes. An amount of money
    only when the question asks for that currency: 50,000€ is not 50,000 yen."""
    value = value.strip()
    if re.fullmatch(r"\d+(\.\d+)?", value) and not _PAY_Q.search(label):
        return value
    years = re.fullmatch(r"(\d+)\s*\+?\s*(years?|yrs?)?", value, re.I)
    if years and not _PAY_Q.search(label):
        return years.group(1)
    return None


def _expected_pay(f: dict, asked: str, profile: dict):
    """The saved pay expectation in the currency asked for, else the job's own: 50,000€
    is no answer in Japan. None when none was saved in it, or for another period."""
    want = _currency(asked) or _currency(" ".join(f["options"])) or {
        _LOCAL_CURRENCY[c] for c in profile.get("job_countries") or () if c in _LOCAL_CURRENCY}
    period = _period(asked) or _period(" ".join(f["options"]))
    for keyword, value in profile.get("extra_answers") or ():
        if not _PAY_Q.search(keyword) or _PAST_PAY_Q.search(keyword) or len(want) != 1 \
                or _currency(value) != want:
            continue
        said = _period(value) or _period(keyword)
        if said and said != (period or "year"):
            continue
        if f["kind"] == "select":
            pick = pay_option(value, f["options"], asked)
            if pick:
                return pick
            continue
        amount = parse_amount(value)
        if f.get("numeric") or _NUMBER_ERROR.search(f.get("error") or ""):
            if amount and re.search(r"万|萬", asked):
                return str(int(float(amount)) // 10000)
            return amount
        return value
    return None


def _answer(f: dict, profile: dict):
    """The value for one field, or None: no confident answer."""
    label, kind, options = f["label"], f["kind"], f["options"]
    asked = asked_text(label)
    numeric = f.get("numeric") or bool(_NUMBER_ERROR.search(f.get("error") or ""))

    foreign = _foreign_language(asked, profile)
    if foreign or foreign is None:
        own = saved_answer(asked, profile.get("extra_answers")) if foreign is None else None
        if foreign and kind in ("select", "multiselect"):
            pick = match_option(options, "No") or next(
                (o for o in options if _NONE_OPTION.fullmatch(o)), None)
            return [pick] if pick and kind == "multiselect" else pick
        if foreign and kind == "text":
            return "0" if numeric else "No" if re.match(r"\s*(do|are|can|is|have)\b", asked, re.I) else "None"
        if own is None:
            return None

    if _PAY_Q.search(asked) and not _PAST_PAY_Q.search(asked) and kind in ("text", "select") \
            and not re.match(r"\s*(are|is|do|does|can|would|will)\b", asked, re.I):
        return _expected_pay(f, asked, profile)

    if _RIGHTS_Q.search(asked):
        # Saved answers say "needs sponsorship", which is true abroad only.
        here = countries_in(asked) or profile.get("job_countries") or set()
        if here and here <= (profile.get("citizen_countries") or set()):
            profile = {**profile, "extra_answers": []}
        elif not profile.get("authorized_countries") \
                and saved_answer(asked, profile.get("extra_answers")) is None:
            return None

    if kind == "agree":
        ans = rule_answer(label, profile)
        return True if ans in ("__agree__", "Yes") else None

    if kind == "text":
        plain = re.sub(r"[*:]", "", asked).strip()
        std = next((n for n, pat in _CONTACT if re.search(pat, plain, re.I)), None) \
            or standard_for_label(asked)
        if std:
            return standard_value(std, profile) or None
    if re.search(r"nationalit|citizenship", asked, re.I) and profile.get("nationality") \
            and saved_answer(asked, profile.get("extra_answers")) is None:
        if kind == "text":
            return profile["nationality"]
        wants = [profile["nationality"], *(c.title() for c in profile.get("citizen_countries") or ())]
        return next((o for w in wants if (o := to_option(w, options, label))), None)

    a = answer_question(Question(f["key"], label, kind, f["required"], options), profile)
    value = a["value"] if a else None
    if kind == "text" and numeric and value is not None:
        return _as_number(value, asked)
    return value


def plan_form(fields: list[dict], profile: dict) -> tuple[list[dict], list[dict]]:
    """``(answers, unanswered)``: what to put in, and the required fields nothing
    answers. A value LinkedIn already filled in stays unless a rule says otherwise
    (contact details are always LinkedIn's) — but one about a language or the right
    to work is never taken on trust."""
    answers, unanswered = [], []
    for f in fields:
        had = f.get("value") and not f.get("invalid") and not f.get("error")
        asked = asked_text(f["label"])
        if had and f["kind"] == "text" and not _LANGUAGE_Q.search(asked) and not _RIGHTS_Q.search(asked):
            continue
        value = _answer(f, profile)
        if value is not None:
            shown = ", ".join(value) if isinstance(value, list) else value
            if not had or (shown is not True and shown != f["value"]):
                answers.append({"field": f["key"], "label": f["label"], "value": value})
        elif had and not _RIGHTS_Q.search(asked) and _foreign_language(asked, profile) is False:
            continue
        elif f["required"] or had or f.get("invalid") or f.get("error"):
            unanswered.append(f)
    return answers, unanswered


def reported(answers: list[dict]) -> list[dict]:
    return [{"label": a["label"],
             "value": yes_no(a["value"]) if isinstance(a["value"], bool) else a["value"]} for a in answers]


# ── forms that stopped us, so the next run doesn't spend a request on them ───

DEFAULT_FORMS_PATH = "data/linkedin_blocked_forms.json"
UNANSWERED_TTL_SECS = 60 * 24 * 3600.0
STUCK_TTL_SECS = 14 * 24 * 3600.0
_KEEP = ("key", "label", "kind", "options", "required", "numeric")


def forms_path() -> str:
    return os.getenv("LINKEDIN_BLOCKED_FORMS") or DEFAULT_FORMS_PATH


def remember_blocked(job_id: str, reason: str, questions: list[dict], *, stuck: bool = False) -> None:
    """``questions``: the fields without an answer. ``stuck``: the page refused to
    move on for a reason we couldn't read."""
    row = {"at": time.time(), "reason": reason, "stuck": stuck,
           "questions": [{k: q.get(k) for k in _KEEP} for q in questions]}

    def add(data: dict, now: float) -> dict:
        kept = {k: v for k, v in data.items()
                if isinstance(v, dict) and v.get("at", 0) > now - UNANSWERED_TTL_SECS}
        return {**kept, job_id: row}

    _shared._update(add, forms_path())


def still_blocked(job_id: str, profile: dict) -> dict | None:
    """``{reason, unanswered}`` when opening this job again would end the same way:
    its questions still have no answer, or its form got stuck recently."""
    row = _shared._read(forms_path()).get(job_id)
    if not isinstance(row, dict):
        return None
    age = time.time() - row.get("at", 0)
    if row.get("stuck"):
        return {"reason": row["reason"], "unanswered": []} if age < STUCK_TTL_SECS else None
    if age >= UNANSWERED_TTL_SECS:
        return None
    _, missing = plan_form(row.get("questions") or [], profile)
    labels = [q["label"] or "(unlabelled question)" for q in missing]
    return {"reason": row["reason"], "unanswered": labels} if labels else None


def wait_for_next(page, before: str, tries: int = 8, pause_ms: int = 500,
                  read: Callable = read_form) -> bool:
    """Did the click move the form on? The page's questions, headings or progress
    change; an error message alone doesn't count."""
    for _ in range(tries):
        page.wait_for_timeout(pause_ms)
        if read(page)["signature"] != before:
            return True
    return False
