"""``Question`` → answer: ``answer_question`` / ``plan_questions`` apply profile and rule
answers, then the optional LLM ``answer_fn``, and report a required question nobody
could answer so the caller skips the job rather than guessing.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from src.jobapply.core.asked import asked_text, saved_answer
from src.jobapply.core.browser import off_loop
from src.jobapply.core.geo import countries_in
from src.jobapply.core.options import (
    _AGREE_RE,
    _DECLINE_RE,
    _SOURCE_PREFS,
    contradicts_work_status,
    degree_level,
    degree_option,
    identity_option,
    match_option,
    pay_option,
    work_status_option,
    years_option,
)
from src.jobapply.core.rules import (
    _PROGRAMMING_Q,
    _home_countries,
    _language_options,
    _programming_options,
    location_parts,
    rule_answer,
    source_option,
    work_status,
)


def to_options(answer, options: list[str], label: str = "") -> list[str]:
    """Every option a list answer (spoken / programming languages) maps onto."""
    if _PROGRAMMING_Q.search(label or ""):
        return _programming_options(answer, options)
    return _language_options(answer, options)


def to_option(answer, options: list[str], label: str = "") -> str | None:
    """Map a heuristic/LLM answer onto one of a select's option labels."""
    if isinstance(answer, list):
        picks = to_options(answer, options, label)
        return picks[0] if picks else None
    if answer == "__agree__":
        return next((o for o in options if _AGREE_RE.match(o.strip())), None)
    match = identity_option if DEMOGRAPHIC_RE.search(label or "") else match_option
    hit = match(options, answer)
    if hit:
        return hit
    if answer.isdigit():
        return years_option(options, int(answer))
    lead = re.match(r"\s*(\d+)\s*(\+|years?|yrs?)?\s*$", answer)
    if lead:  # "5 years" against "3-5 years" / "5+ years"
        return years_option(options, int(lead.group(1)))
    pay = pay_option(answer, options, label)
    if pay:  # "50,000€" against "Up to 70,000€" / "70,000€ - 80,000€"
        return pay
    if answer == "No":
        # Sentence-style options: "I have never worked at Robinhood", "I do not…",
        # and a residency list's "Others" ("Citizen / PR / Others").
        # "None of the above" first, and never one that states a citizenship on
        # the way: "I am a citizen of Cuba, Iran, … AND I am NOT a U.S. person"
        # (Snowflake, found before submitting 2027-01-02).
        none = next((o for o in options if re.match(r"\s*none of (the above|these)\b", o, re.I)), None)
        return none or next((o for o in options if re.search(r"\b(never|not|don.?t|no)\b", o, re.I)
                             and not re.search(r"\bi am an? (citizen|national|resident) of\b", o, re.I)), None) \
            or next((o for o in options if re.fullmatch(r"\s*(others?|none( of the above)?)\s*", o, re.I)), None)
    if "," in answer:  # "Taipei, Taiwan" against a country list → "Taiwan"
        for part in reversed(location_parts(answer)):
            hit = match(options, part)
            if hit:
                return hit
    if answer == "__source__":
        for pat in _SOURCE_PREFS:
            hit = next((o for o in options if re.search(pat, o, re.I)), None)
            if hit:
                return hit
        return None
    return None


# Questions whose answer is a legal statement, a binding number or a credential:
# work authorization, criminal record, pay, dates, licences, identity numbers,
# legal undertakings. An LLM answerer may answer one only from the candidate's
# own stated facts, and must flag it for review (``is_sensitive``; the apply
# flows record these as ``sensitive``). Self-identification (``DEMOGRAPHIC_RE``)
# is different: a model is never asked, the only answer is the decline option.
SENSITIVE_RE = re.compile(
    r"authori[sz]\w* to work|(right|eligib\w+|entitled|permitted|allowed|able) to (legally )?work|legally\b|"
    r"work (permit|visa|authori[sz]ation)|\bvisas?\b|sponsor|citizen|nationalit|immigration|"
    r"permanent residen|residency status|"
    r"criminal|convict|felony|misdemeanou?r|\barrest|background (check|screening)|"
    r"salary|salaries|compensation|remuneration|\bpay\b|\bwages?\b|\bctc\b|"
    r"(hourly|daily|day|expected|desired) rate|"
    r"notice period|start date|when (can|could|would) you (start|join)|(available|able) to (start|join)|"
    r"earliest\b.{0,30}\b(start|join)|date of birth|\bdob\b|"
    r"clearance|certif|licen[cs]e|accredit|"
    r"passport|social security|\bssn\b|national (id|insurance)|tax (id|number|file)|"
    r"\bid(entification)? (number|no\b)|"
    r"non-?compete|non-?solicit|conflict of interest|restrictive covenant|"
    r"government official|politically exposed|under penalty", re.I)


def is_sensitive(label: str) -> bool:
    """Is this a question whose LLM answer must be flagged for the candidate's review?"""
    return bool(SENSITIVE_RE.search(label or ""))


def call_answer_fn(answer_fn: Callable, label: str, kind: str, options: list[str]) -> str:
    if DEMOGRAPHIC_RE.search(label or ""):
        return ""   # an identity is never guessed
    try:
        return (off_loop(answer_fn, label, kind, options) or "").strip()
    except Exception:  # noqa: BLE001 — an LLM failure just leaves it unanswered
        return ""


# ── normalized form question → planned answer ────────────────────────────────

QuestionKind = Literal["text", "select", "multiselect", "file"]


@dataclass
class Question:
    """One answerable form field, in a shape every ATS adapter can produce.

    ``key`` is whatever the adapter fills by (DOM id / API field name);
    ``kind`` is ``text`` (input or textarea), ``select``, ``multiselect`` or
    ``file``; ``options`` are the choice labels for select kinds."""
    key: str
    label: str
    kind: QuestionKind
    required: bool = False
    options: list[str] = field(default_factory=list)


_LOCATED_OR_RELOCATE_Q = re.compile(
    # Places may stand between: "living in France, Spain or Belgium, or willing to relocate?"
    r"\b(located|based|living|live|reside|residing) in\b[^?]{0,80}?,? (and/)?or (be |are you )?"
    r"(willing|open|able) to relocat(e|ing)\b")


_AUTH_BASIS_Q = re.compile(r"basis of (your )?(right|eligibility|authori[sz]ation) to work|"
                           r"(right|eligibility) to work.{0,40}\b(basis|status|type)\b|"
                           r"(work|immigration|visa) (authori[sz]ation )?status")


_PLAIN_YES_NO = re.compile(r"\s*(yes|no)\s*[.!]?\s*$", re.I)


_NEEDS_SPONSOR_OPT = re.compile(r"\b(will|would|do|shall|currently)\s+(require|need)\b.*"
                                r"\b(sponsor\w*|immigration support|visa)\b", re.I)


_NO_SPONSOR_OPT = re.compile(r"\bnot (require|need)|\bwithout\b|\bno sponsor", re.I)


_WILLING = re.compile(r"(?<!not )\b(willing|open) to relocat", re.I)


def _willing_to_relocate(profile: dict) -> str | None:
    """"Yes" / "No" from the candidate's own saved answers, else None. A saved
    statement counts too: "No, but I am willing to relocate." """
    ans = rule_answer("Are you willing to relocate?", profile)
    if ans in ("Yes", "No"):
        return ans
    said = [a for k, a in profile.get("extra_answers") or () if "relocat" in k.lower()]
    return "Yes" if any(_WILLING.search(a) for a in said) else None


def _located_or_relocate_option(label: str, profile: dict, options: list[str]) -> str | None:
    """The option for "located in or willing to relocate to <country>?": live
    there → the "yes, I live there" one; else the "willing / not willing to
    relocate" one, by the profile's own relocation answer. None if unsure.

    With only Yes / No to choose from, either half makes it "Yes" (Alan, live
    2027-01-02: "No" for a candidate willing to relocate)."""
    named, here = countries_in(asked_text(label).lower()), _home_countries(profile)
    if options and all(_PLAIN_YES_NO.match(o) for o in options):
        ans = "Yes" if named & here else _willing_to_relocate(profile)
        if ans == "No" and not (named and here):
            return None  # may live there already
        return match_option(options, ans) if ans else None
    if not named or not here:
        return None
    if named <= here:
        return next((o for o in options if re.match(r"\s*yes\b", o, re.I)
                     and not re.search(r"relocat", o, re.I)), None)
    willing = _willing_to_relocate(profile)
    if willing == "Yes":
        return next((o for o in options if re.search(r"willing to relocate|open to relocat", o, re.I)
                     and not re.search(r"\bnot (willing|open)", o, re.I)), None)
    if willing == "No":
        return next((o for o in options if re.search(r"\bnot (willing|open)", o, re.I)), None)
    return None


# A prompt for a written answer, never for a word or a place.
_ESSAY_Q = re.compile(r"\bin (a|one|two|\d)[\w\s–-]{0,12}(paragraphs?|lines|sentences)\b|"
                      r"\b(tell us about|walk us through) (a|an|the|your experience)\b|^\s*describe (a|an|the)\b")


_YES_NO_Q = re.compile(r"\s*(are|am|do|does|did|have|has|had|is|was|were|will|would|can|could|"
                       r"should|shall|may)\b", re.I)


def answer_question(q: Question, profile: dict,
                    answer_fn: Callable[[str, str, list[str]], str] | None = None,
                    ) -> dict | None:
    """Plan the answer for one custom question, or None when we have no
    confident answer (the caller decides whether that blocks the job).

    Returns ``{field, kind, value, label}``: ``value`` is a str, or a list for
    ``multiselect``. ``answer_fn(label, kind, options) -> str`` is consulted
    only for REQUIRED questions the rules miss; return "" to abstain. A
    question whose answer must not be guessed (work authorization for a job in
    an unknown country), or that asks the candidate to self-identify
    (``DEMOGRAPHIC_RE``), is never sent to ``answer_fn``."""
    label, kind, options, required = q.label, q.kind, q.options, q.required
    asked = asked_text(label).lower()

    def ans_dict(value) -> dict:
        return {"field": q.key, "kind": kind, "value": value, "label": label}

    if kind == "select" and _LOCATED_OR_RELOCATE_Q.search(asked):
        # "Are you located in or willing to relocate to the United States?"
        # with "Yes, I live in the US." / "No, but I am willing to relocate."
        # options: a plain "Yes" (from "relocate: Yes") picked the first — a
        # claim to live there (Tailscale, live 2026-12-22). Decide it here.
        pick = _located_or_relocate_option(label, profile, options)
        if not pick:
            # The label names no country ("…the country for which you are
            # applying"), so the rule can't tell. A saved answer that IS one of
            # the options, word for word, is the candidate's own pick — unlike
            # a plain "Yes", it can't land on the wrong statement.
            saved = saved_answer(label, profile.get("extra_answers"))
            pick = saved if saved in options else None
        return ans_dict(pick) if pick else None
    ans = rule_answer(label, profile)
    if ans == "__skip__":
        return None  # must not be guessed — neither by rules nor the LLM
    if kind == "select" and ans in ("Yes", "No") and _AUTH_BASIS_Q.search(asked) \
            and not any(_PLAIN_YES_NO.match(o) for o in options):
        # "Please confirm the basis of your right to work" with statements for
        # options: "No" fuzzy-matched "…work permit NOT requiring sponsorship"
        # (BeyondTrust, live 2026-12-22). Only the "will require sponsorship"
        # statement is safe to pick for "not authorized"; skip otherwise.
        if ans == "No":
            pick = next((o for o in options if _NEEDS_SPONSOR_OPT.search(o)
                         and not _NO_SPONSOR_OPT.search(o)), None)
            return ans_dict(pick) if pick else None
        return None
    if kind == "multiselect" and isinstance(ans, list):
        picks = to_options(ans, options, label)
        return ans_dict(picks) if picks else None
    if kind == "multiselect" and isinstance(ans, str) and "," in ans and ans not in options:
        # A saved answer listing several options ("Python Advanced, Java
        # Advanced"): all of them, but only when every one is on the list.
        by_name = {o.strip().lower(): o for o in options}
        parts = [by_name.get(a.strip().lower()) for a in ans.split(",") if a.strip()]
        if parts and all(parts):
            return ans_dict(list(dict.fromkeys(parts)))
    if kind in ("select", "multiselect"):
        pick = source_option(options, profile) if ans == "__source__" else None
        pick = pick or (to_option(ans, options, label) if ans else None)
        if pick is None and isinstance(ans, str) and degree_level(ans) \
                and ans == (profile.get("education") or {}).get("degree"):
            # The profile's degree onto the list's wording ("Master's Degree" →
            # "Masters"), only when exactly one option is at that level. Only
            # for the degree itself: a school ("國立臺灣大學") also reads as a
            # bachelor's level and must not pick another university.
            pick = degree_option(options, ans)
        if pick is None and ans and profile.get("extra_answers"):
            # An extra answer is a keyword match, so one written for
            # another question ("currently reside: Taiwan") can catch
            # this one ("…sponsorship in the country where you currently
            # reside?"). If it fits none of the options, use the rules.
            fallback = rule_answer(label, {**profile, "extra_answers": []})
            if fallback and fallback != "__skip__":
                pick = to_option(fallback, options, label)
        status = work_status(label, profile) if ans not in options else None
        if status and (pick is None or contradicts_work_status(pick, *status)):
            # Options that are statements: the wording nearest to "No" can be
            # "…a valid work permit and do NOT need a company to sponsor my
            # visa" (Teya), and "Yes, I need sponsorship" can land on "Yes, I
            # have the legal right…" (Lightspeed). Go by what each one says.
            contradiction = pick is not None
            pick = work_status_option(options, *status)
            if pick is None and contradiction:
                return None
        if pick is None and required and len(options) == 1:
            # A required single-option select ("I agree", "Aceito os
            # termos…") is an acknowledgement — the only way to apply.
            pick = options[0]
        if pick is None and required and answer_fn is not None:
            pick = match_option(options, call_answer_fn(answer_fn, label, "select", options))
        if pick is None and required:
            pick = next((o for o in options if _DECLINE_RE.search(o)), None) \
                if DEMOGRAPHIC_RE.search(label) else None
        if pick is None:
            return None
        return ans_dict([pick] if kind == "multiselect" else pick)
    if kind == "text":
        if _ESSAY_Q.search(asked) and (isinstance(ans, list) or ans in (
                "Yes", "No", "__source__", profile.get("location"))):
            # A word in the prompt matched a short-answer rule: "what language
            # you used" got "English, Chinese", "how did you find it" (a bug)
            # got "Company careers page".
            ans = None
        if isinstance(ans, list):
            ans = ", ".join(ans)
        if ans == "__source__":
            ans = "Company careers page"
        elif ans == "__agree__":
            ans = None
        elif ans in ("Yes", "No") and not _YES_NO_Q.match(label) \
                and saved_answer(label, profile.get("extra_answers")) != ans:
            # An INFERRED Yes/No only answers a yes/no question: "If you
            # selected a valid work permit, please specify which type" is not
            # one. The user's own Extra Answers are always kept (PR review).
            ans = None
        if not ans and required and answer_fn is not None:
            ans = call_answer_fn(answer_fn, label, "text", [])
        return ans_dict(ans) if ans else None
    return None  # file uploads etc. are the adapter's job


# Voluntary self-identification (EEO / diversity surveys): the only answer we
# ever give is the decline option. "18 years of age or older?" is NOT one —
# only a question asking for the age itself.
DEMOGRAPHIC_RE = re.compile(
    r"gender|\bsex\b|race|ethnic|veteran|disabilit|neurodivers|pronoun|sexual orientation|"
    r"hispanic|latin[ao]?\b|first generation|what.?s your age|\byour age\b|age (range|group|bracket)",
    re.I)


def decline_option(options: list[str]) -> str | None:
    """The "decline to self-identify" option of an EEOC / demographic question —
    the only answer we ever give one: never a guessed identity."""
    return next((o for o in options if _DECLINE_RE.search(o)), None)


def plan_questions(questions: list[Question], profile: dict,
                   answer_fn: Callable[[str, str, list[str]], str] | None = None,
                   ) -> tuple[list[dict], list[str]]:
    """``answer_question`` over a flat list. Returns ``(answers, unanswered)``
    where ``unanswered`` holds the labels of REQUIRED questions with no answer —
    the caller should skip such a job rather than submit a guess."""
    answers: list[dict] = []
    unanswered: list[str] = []
    for q in questions:
        a = answer_question(q, profile, answer_fn)
        if a is not None:
            answers.append(a)
        elif q.required:
            unanswered.append(q.label or "(unlabelled question)")
    return answers, unanswered
