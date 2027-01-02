"""The candidate profile: parsing the run-form inputs, ``build_profile``, the default
answers file, standard-field values and date answers.
"""
import os
import re

from src.jobapply.core.geo import countries_in, job_countries
from src.jobapply.core.matching import split_list
from src.jobapply.core.rules import location_parts, profile_url_field, rule_answer


def with_job_location(profile: dict, location: str | None, company: str | None = None,
                      aliases: tuple[str, ...] = ()) -> dict:
    """The profile with the job's countries attached, so a generic "are you
    authorized to work in the country you applied for?" is judged against the
    job. ``None`` (no location known) leaves the profile as it is. ``company``
    (the hiring company) tells "have you worked for us before?" apart from a
    question about another employer."""
    if company:
        profile = {**profile, "job_company": company}
    if aliases:
        profile = {**profile, "job_company_aliases": tuple(a for a in aliases if a)}
    if location is None:
        return profile
    return {**profile, "job_countries": job_countries(location)}


# ── profile-field parsing (shared run-form inputs) ───────────────────────────

_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def parse_start(text: str) -> dict:
    """"2025-06" / "06/2025" / "June 2025" → {start_month: "June", start_year: "2025"}."""
    t = (text or "").strip()
    year = re.search(r"\b(19|20)\d{2}\b", t)
    month = None
    m = re.search(r"\b(1[0-2]|0?[1-9])\b", re.sub(r"\b(19|20)\d{2}\b", "", t))
    if m:
        month = _MONTHS[int(m.group(1)) - 1]
    else:
        month = next((mo for mo in _MONTHS if mo[:3].lower() in t.lower()), None)
    if not (year and month):
        return {}
    return {"start_month": month, "start_year": year.group(0)}


def parse_amount(text: str) -> str | None:
    """The number in a salary answer, for a ``type=number`` box. Only clear
    formats; anything ambiguous is refused (None), never reinterpreted:
    "5500" / "5,500" / "5.500" / "5 500" → "5500"; "5,500.50" / "5.500,50" →
    "5500.50"; "5500.50" / "5500,50" → "5500.50". ("5500,50" is never 550050.)"""
    m = re.search(r"\d(?:[\d.,\u00a0 ]*\d)?", text or "")
    if not m:
        return None
    t = re.sub(r"[\u00a0 ]", "", m.group(0))
    if re.fullmatch(r"\d+", t):
        return t
    grouped = re.fullmatch(r"(\d{1,3}(?:([.,])\d{3})+)(?:([.,])(\d{1,2}))?", t)
    if grouped and grouped.group(2) != grouped.group(3):
        whole = re.sub(r"[.,]", "", grouped.group(1))
        return f"{whole}.{grouped.group(4)}" if grouped.group(4) else whole
    decimal = re.fullmatch(r"(\d+)[.,](\d{1,2})", t)
    if decimal:
        return f"{decimal.group(1)}.{decimal.group(2)}"
    return None


def parse_extra_answers(text: str) -> list[tuple[str, str]]:
    """``keyword: answer`` lines → [(keyword, answer)]."""
    out = []
    for line in (text or "").splitlines():
        if ":" in line:
            kw, ans = line.split(":", 1)
            if kw.strip() and ans.strip():
                out.append((kw.strip(), ans.strip()))
    return out


# The candidate's standing answers to personal questions ("bonded: No",
# "academic ranking: 11%-20%"), in the same ``keyword: answer`` lines as a run's
# extra_answers, applied to every run after that run's own. Personal data:
# under data/, which is git-ignored. Lines starting with "#" are comments.
DEFAULT_ANSWERS_PATH = "data/default_answers.txt"


def default_answers(path: str | None = None) -> list[tuple[str, str]]:
    """The saved default answers; [] when there is no file."""
    path = path or os.getenv("ATS_DEFAULT_ANSWERS_FILE", DEFAULT_ANSWERS_PATH)
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    return parse_extra_answers("\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")))


def parse_years(text: str) -> dict:
    """"2011-2013" / "2011 – 2013" → {"start_year": "2011", "end_year": "2013"};
    one year is the end (graduation) year; nothing usable → {}."""
    years = re.findall(r"\b(?:19|20)\d{2}\b", text or "")
    if len(years) >= 2:
        return {"start_year": years[0], "end_year": years[1]}
    return {"end_year": years[0]} if years else {}


def build_profile(*, first_name: str, last_name: str, email: str, phone: str = "",
                  current_location: str = "", linkedin_url: str = "", github_url: str = "",
                  website_url: str = "", years_experience=3, salary_expectation: str = "",
                  work_authorized: bool = True, needs_sponsorship: bool = False,
                  authorized_countries: str = "", citizen_countries: str = "",
                  resume_path: str = "",
                  cover_letter_path: str | None = None, cover_letter_text: str = "",
                  extra_answers: str = "", current_salary: str = "", notice_period: str = "",
                  languages: str = "", programming_languages: str = "", ai_experience: str = "",
                  reason_for_leaving: str = "", has_criminal_record: bool = False,
                  school: str = "", degree: str = "", discipline: str = "",
                  school_years: str = "",
                  current_company: str = "", current_title: str = "",
                  current_start: str = "") -> dict:
    """The candidate profile every planner reads, from the run-form inputs."""
    try:
        years = int(years_experience)  # preserve an explicit 0 (entry-level)
    except (TypeError, ValueError):
        years = 3
    answers = parse_extra_answers(extra_answers) + default_answers()
    return {
        "first_name": first_name.strip(), "last_name": last_name.strip(),
        "email": email.strip(), "phone": (phone or "").strip(),
        "location": (current_location or "").strip(),
        "linkedin_url": (linkedin_url or "").strip(), "github_url": (github_url or "").strip(),
        "website_url": (website_url or "").strip(), "years": years,
        "salary": (salary_expectation or "").strip(),
        "work_authorized": bool(work_authorized),
        "needs_sponsorship": bool(needs_sponsorship),
        "authorized_countries": set().union(*(countries_in(c) for c in
                                              split_list(authorized_countries) + split_list(citizen_countries))),
        # Countries where the candidate holds a permanent right to work (citizen /
        # permanent resident): sponsorship is never needed there. Unlike
        # authorized_countries, which also covers a temporary visa (F-1 / OPT).
        "citizen_countries": set().union(*(countries_in(c) for c in split_list(citizen_countries))),
        "resume_path": resume_path, "cover_letter_path": cover_letter_path,
        "cover_letter_text": (cover_letter_text or "").strip(),
        # The run's own answers first (the first matching keyword wins), then
        # the candidate's saved defaults.
        "extra_answers": answers,
        # "past employers: Acme, Globex" among those lines: who "have you worked
        # for us before?" is "Yes" for.
        "past_employers": split_list(next((a for k, a in answers if k.lower() == "past employers"), "")),
        "current_salary": (current_salary or "").strip(),
        "notice_period": (notice_period or "").strip(),
        "languages": languages or "",
        "programming_languages": programming_languages or "",
        "ai_experience": (ai_experience or "").strip(),
        "reason_for_leaving": (reason_for_leaving or "").strip(),
        "has_criminal_record": bool(has_criminal_record),
        "education": {"school": (school or "").strip(), "degree": (degree or "").strip(),
                      "discipline": (discipline or "").strip(), **parse_years(school_years)},
        "employment": {"company": (current_company or "").strip(),
                       "title": (current_title or "").strip(), **parse_start(current_start)},
    }


def standard_value(name: str, profile: dict) -> str:
    """A system field every ATS asks for, by its canonical name: first_name,
    last_name, full_name, email, phone, location, city, linkedin, github,
    website, current_company, current_title, resume, cover_letter_file,
    cover_letter_text. "" when the profile has none."""
    first, last = profile.get("first_name", ""), profile.get("last_name", "")
    emp = profile.get("employment") or {}
    values = {
        "first_name": first, "last_name": last, "full_name": f"{first} {last}".strip(),
        "email": profile.get("email", ""), "phone": profile.get("phone", ""),
        "location": profile.get("location", ""),
        "city": (location_parts(profile.get("location", "")) or [""])[0],
        "linkedin": profile.get("linkedin_url", ""), "github": profile.get("github_url", ""),
        "website": profile.get("website_url", "") or profile.get("github_url", ""),
        "current_company": emp.get("company", ""), "current_title": emp.get("title", ""),
        "resume": profile.get("resume_path", ""),
        "cover_letter_file": profile.get("cover_letter_path") or "",
        "cover_letter_text": profile.get("cover_letter_text", ""),
    }
    return str(values.get(name) or "")


# Contact-field labels → standard_value() names, for ATSs that don't mark their
# built-in fields (Ashby / Workable custom "Phone Number", "Linkedin", …).
_STANDARD_LABELS = (
    ("first_name", r"^(legal )?first name$|^given name$"),
    ("last_name", r"^(legal )?(last|family) name$|^surname$"),
    ("full_name", r"^(full |legal |your )?name$|^full legal name$"),
    ("email", r"^(e-?mail|email address)$"),
    ("phone", r"^(phone|mobile|cell|telephone)( (number|no\.?))?$"),
)


def standard_for_label(label: str) -> str | None:
    """The standard_value() name a plain contact-field label asks for, or None."""
    site = profile_url_field(label)
    if site:
        return site
    t = re.sub(r"[*:✱]", "", (label or "").lower()).strip()
    t = re.sub(r"\s*\((optional|required)\)$", "", t)
    # Workday in CJK locales: "Given Name - Western Script" is the romanised
    # name (the profile's); the "Local Script" one isn't, so it stays unmapped.
    t = re.sub(r"\s*[-–(]\s*western script\)?$", "", t)
    if len(t.split()) > 5:  # contact-field labels are a few words
        return None
    for name, pat in _STANDARD_LABELS:
        if re.search(pat, t):
            return name
    return None


# Whole numbers only: "1.5 months" must not read as "5 months".
_NOTICE_RE = re.compile(r"(?<![\d.])(\d+)(?!\.\d)\s*(day|week|month)", re.I)


def start_date_from_notice(notice: str, today=None):
    """The earliest start date a notice period implies ("2 weeks" → today + 14
    days, "immediately" → today), or None when it can't be read — a date
    question is then left to extra_answers / the LLM rather than guessed."""
    from datetime import date, timedelta
    today = today or date.today()
    t = (notice or "").strip().lower()
    if not t:
        return None
    if re.search(r"immediate|asap|right away|\bnow\b", t):
        return today
    m = _NOTICE_RE.search(t)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    return today + timedelta(days=n * {"day": 1, "week": 7, "month": 30}[unit])


_START_DATE_Q = re.compile(r"\b(start|join|commence|availab|notice)", re.I)


# Dates of something else: a past job, a course, a document. The notice period
# says nothing about them.
_OTHER_DATE_Q = re.compile(r"\bdid\b|\bstarted\b|\bprevious|\bformer\b|\blast\b|"
                           r"\bcurrent (job|role|position|employ)|graduat|\bschool|universit|\bdegree|"
                           r"\bbirth|expir|\bvisa\b|\bpermit\b", re.I)


def date_answer(label: str, profile: dict) -> str | None:
    """A date question's answer as ``MM/DD/YYYY``, or None. An extra answer
    that is already a date wins; "When can you start?" is otherwise worked out
    from the notice period (an extra answer's "2 weeks", else the profile's)."""
    raw = rule_answer(label, profile)
    raw = raw.strip() if isinstance(raw, str) else None
    if raw and re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", raw):
        return raw
    if raw and (m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)):
        return f"{m[2]}/{m[3]}/{m[1]}"
    if _START_DATE_Q.search(label) and not _OTHER_DATE_Q.search(label):
        when = start_date_from_notice(raw if raw is not None else profile.get("notice_period", ""))
        return when.strftime("%m/%d/%Y") if when else None
    return None
