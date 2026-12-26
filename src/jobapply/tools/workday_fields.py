"""Answering one Workday form field — pure, unit-tested. Split out of ``ats_workday``.
"""
import re
from datetime import datetime

from src.jobapply.tools.ats_common import (
    _MONTHS,
    Question,
    answer_question,
    degree_option,
    match_option,
    split_list,
    standard_for_label,
    standard_value,
)

# ── answering one field (pure: unit-tested) ──────────────────────────────────

MAX_STEPS = 9


# Workday's own My Information fields the shared rules don't cover.
SYSTEM_DEFAULTS = ((r"phone device type", "Mobile"),)


_TICK_RE = re.compile(r"agree|acknowledge|certify|terms|consent|i have read|read and understand|"
                      r"confirm (the|this) statement|i confirm (that )?the (data|information)", re.I)  # Adobe: its Terms & Conditions box


_PLACEHOLDER = ("", "select one")


_SKILLS_RE = re.compile(r"\bskills?\b", re.I)


def search_hit(texts: list[str], term: str, loose: bool = False) -> int | None:
    """Index of the search result that IS ``term`` ("Physics", never "Applied
    Physics"). ``loose`` also takes an item naming it first ("Python
    (Programming Language)"), for skills. A name followed by its translation
    ("National Example University (國立範例大學)") is the same name; one with
    more after it ("… University of Arts", "… (Berkeley)") is not."""
    want = term.strip().casefold()
    hit = next((i for i, t in enumerate(texts) if t.strip().casefold() == want), None)
    if hit is None and want:
        hit = next((i for i, t in enumerate(texts)
                    if (m := re.fullmatch(rf"{re.escape(want)}\s*[(（]([^()（）]+)[)）]", t.strip().casefold()))
                    and not re.search(r"[a-z]", m.group(1))), None)
    if hit is None and loose and want:
        hit = next((i for i, t in enumerate(texts)
                    if re.match(rf"{re.escape(want)}(\s*[(\-,:]|$)", t.strip().casefold())), None)
    return hit


def source_search_terms(label: str, profile: dict) -> list[str]:
    """What to type into a long "How did you hear?" prompt whose first page
    has no fitting item: the user's own answer for it (extra answers / saved
    defaults), then the usual source order (company site, job board, other)."""
    lbl = label.lower()
    own = [a for kw, a in profile.get("extra_answers") or [] if kw.lower() in lbl]
    terms = own + ["Website", "Career", "LinkedIn", "Job Board", "Other"]
    return list(dict.fromkeys(t.strip() for t in terms if t and t.strip()))


def experience_plan(f: dict, profile: dict) -> dict | None | bool:
    """My Experience's built-in sections, keyed by automation id: the current
    job (from current_company / current_title / current_start), the highest
    degree, and the first spoken language with its level ("<language>
    proficiency" in extra_answers / saved defaults). False when ``f`` isn't
    one of them; None when it is but the profile has no answer."""
    fid, kind = f.get("field") or "", f["kind"]
    options = [o for o in f.get("options") or [] if o.strip().lower() not in _PLACEHOLDER]
    emp, edu = profile.get("employment") or {}, profile.get("education") or {}
    fill = lambda v: {"action": "fill", "value": v} if v else None  # noqa: E731
    if fid == "formField-jobTitle":
        return fill(emp.get("title"))
    if fid == "formField-companyName":
        return fill(emp.get("company"))
    if fid == "formField-currentlyWorkHere":
        # The profile's job is the current one (it has a start, never an end).
        return {"action": "tick", "value": "checked"} if emp.get("start_year") else None
    if fid == "formField-startDate":
        month = _MONTHS.index(emp["start_month"]) + 1 if emp.get("start_month") in _MONTHS else 0
        return {"action": "date", "value": f"{month:02d}/{emp['start_year']}"} \
            if month and emp.get("start_year") else None
    if kind == "date" and re.search(r"today'?s date", f["label"], re.I):
        # "Please enter today's date on your acknowledgement." (PayPal)
        return {"action": "date", "value": datetime.now().strftime("%m/%d/%Y")}
    if fid == "formField-dateSignedOn":
        # The voluntary self-identification form's signing date: today.
        return {"action": "date", "value": datetime.now().strftime("%m/%d/%Y")}
    if fid == "formField-endDate":
        return None  # the current job has none: "I currently work here" hides it
    if fid in ("formField-firstYearAttended", "formField-lastYearAttended"):
        # Education years: "first year attended: 2011" in extra answers / defaults.
        from src.jobapply.tools.ats_common import rule_answer
        key = "first year attended" if fid.endswith("firstYearAttended") else "last year attended"
        year = rule_answer(key, {"extra_answers": profile.get("extra_answers") or []})
        return {"action": "date", "value": str(year)} \
            if isinstance(year, str) and re.fullmatch(r"(19|20)\d\d", year.strip()) else None
    if kind == "selectinput" and _SKILLS_RE.search(f["label"]):
        # "Type to Add Skills": a search-as-you-type prompt with no items until
        # something is typed. Search the profile's programming languages (true
        # facts from the run form); an already-chosen skill is kept.
        if f.get("value"):
            return {"action": "keep", "value": f["value"]}
        progs = split_list(profile.get("programming_languages") or "")
        return {"action": "search", "value": progs[0], "terms": progs[:3]} if progs else None
    if fid == "formField-fieldOfStudy":
        # A long searchable list: search the profile's discipline, pick only an exact item.
        return {"action": "search", "value": edu["discipline"]} if edu.get("discipline") else None
    if fid == "formField-school" and kind == "selectinput":
        # The school as a searchable list (PwC, NTU): it opens empty ("No
        # Items.") until something is typed.
        if f.get("value"):
            return {"action": "keep", "value": f["value"]}
        return {"action": "search", "value": edu["school"]} if edu.get("school") else None
    if fid == "formField-schoolName":
        return fill(edu.get("school"))
    if fid == "formField-degree" and kind == "listbox":
        pick = degree_option(options, edu.get("degree") or "")
        return {"action": "pick", "value": pick} if pick else None
    lang = (split_list(profile.get("languages") or "") or [""])[0]
    if fid == "formField-language" and kind == "listbox":
        pick = next((o for o in options if lang and o.lower() == lang.lower()), None)
        return {"action": "pick", "value": pick} if pick else None
    if kind == "listbox" and re.fullmatch(r"(overall|proficiency|level)( level| proficiency)?", f["label"].strip().lower()):
        # Every "<language> proficiency" answer in order, the first one this
        # scale offers: "4 - Fluent" where it exists, "3 - Advanced" on a scale
        # topped by "4 - Native" (Trend Micro).
        key = f"{lang} proficiency".lower()
        levels = [a for kw, a in profile.get("extra_answers") or [] if lang and kw.lower() == key]
        pick = next((hit for lv in levels if (hit := match_option(options, lv))), None)
        return {"action": "pick", "value": pick} if pick else None
    return False


def plan_field(f: dict, profile: dict, answer_fn=None) -> dict | None:
    """What to do with one scraped ``formField``: ``{"action": "pick"|"fill"|
    "tick", "value"}``, or None when there's no confident answer. ``f`` is
    ``{label, kind, required, options}`` (see ``FIELDS_JS``)."""
    label, kind, required = f["label"], f["kind"], f["required"]
    options = [o for o in f.get("options") or [] if o.strip().lower() not in _PLACEHOLDER]
    section = experience_plan(f, profile)
    if section is not False:
        return section
    for pat, default in SYSTEM_DEFAULTS:
        # G-Research's guest form makes Phone Device Type a prompt (selectinput).
        if re.search(pat, label, re.I) and kind in ("listbox", "radio", "selectinput") and options:
            pick = match_option(options, default)
            return {"action": "pick", "value": pick} if pick else None
    if kind in ("listbox", "radio", "selectinput"):
        if kind == "selectinput" and not options:
            return None  # a search-as-you-type prompt (skills): nothing to pick
        ans = answer_question(Question(label, label, "select", required, options), profile, answer_fn)
        return {"action": "pick", "value": ans["value"]} if ans else None
    if kind == "checkbox":
        # Only a required acknowledgement / terms box is ticked; nothing else.
        if required and _TICK_RE.search(label + " " + " ".join(options)):
            return {"action": "tick", "value": "checked"}
        # Voluntary self-identification ("Please check one of the boxes
        # below:" for disability): only ever the decline box.
        from src.jobapply.tools.ats_common import DEMOGRAPHIC_RE, decline_option
        if re.search(r"disabilit|veteran|gender|race|ethnic", " ".join(options), re.I) \
                or DEMOGRAPHIC_RE.search(label):
            pick = decline_option(options)
            return {"action": "ticks", "value": [pick]} if pick else None
        # "Choose all cities you would accept": the boxes an answer names
        # (extra_answers / saved defaults), each matched to its option; nothing
        # when any named one isn't there.
        if len(options) > 1:
            from src.jobapply.tools.ats_common import rule_answer, to_option
            ans = rule_answer(label, {"extra_answers": profile.get("extra_answers") or []})
            names = split_list(ans) if isinstance(ans, str) else []
            picks = [match_option(options, n) for n in names]
            if picks and all(picks):
                return {"action": "ticks", "value": list(dict.fromkeys(picks))}
            # "Have you ever worked at Adobe in the following capacity:" with
            # "I have not worked for Adobe in the past.": a rule's "No" ticks
            # the box that says so (Adobe, live), and nothing else.
            if rule_answer(label, profile) == "No":
                none = to_option("No", options)
                if none and re.search(r"\b(not|never|none)\b", none, re.I):
                    return {"action": "ticks", "value": [none]}
        return None
    if kind == "text":
        std = standard_for_label(label)
        value = standard_value(std, profile) if std else ""
        if std == "phone" and f.get("phone_code"):
            value = national_number(value, f["phone_code"])
        if not value:
            ans = answer_question(Question(label, label, "text", required, []), profile, answer_fn)
            value = ans["value"] if ans else ""
        return {"action": "fill", "value": str(value)} if value else None
    if kind == "date":
        # "What is your desired start date?" (Darktrace, live 2026-12-23).
        from src.jobapply.tools.ats_common import date_answer
        value = date_answer(label, profile)
        return {"action": "date", "value": value} if value else None
    return None  # multi-select prompts: left to the user


def national_number(phone: str, phone_code: str) -> str:
    """The number to type next to Workday's Country Phone Code widget, which
    holds the country code itself ("Taiwan (+886)"): a profile phone of
    "+886 963335868" becomes "963335868" (Workday rejects the "+886" as "not a
    valid format"). A phone in another country's code, or with none, is kept
    as typed, minus the formatting."""
    code = re.search(r"\+\s*(\d{1,4})", phone_code or "")
    digits = re.sub(r"\D", "", phone or "")
    if not phone.strip().startswith("+"):
        return phone.strip()
    if code and digits.startswith(code.group(1)):
        return digits[len(code.group(1)):]
    return phone.strip()
