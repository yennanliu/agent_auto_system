"""Mapping an answer onto a form's own options: fuzzy option matching, numeric ranges,
years, pay (currency / period) and degree levels. Pure.
"""
import re

# ── answer planning (pure; unit-tested) ──────────────────────────────────────

# Every wording of "I'd rather not self-identify" seen on real forms
# (3M's Workday uses "Not declared").
_DECLINE_RE = re.compile(r"decline|don.?t (wish|want)|do not (wish|want)|prefer not|preferred not|not to (say|answer|disclose)|"
                         r"not declared|undeclared|undisclosed|not specified|choose not|rather not", re.I)


_AGREE_RE = re.compile(r"^(yes|i agree|i acknowledge|i consent|i understand|i confirm|i accept|agree|acknowledge|confirm|accept)", re.I)


# Most-truthful first: adapters find jobs on the employer's own ATS board.
_SOURCE_PREFS = (r"company (web)?site|careers? (page|site|website)|company careers|website",
                 r"job board|online|internet|search engine|third.party", r"\bother\b")


def match_option(options: list[str], want: str) -> str | None:
    """The option label best matching ``want``: exact, then prefix, then
    substring (all case-insensitive). None if nothing matches."""
    w = (want or "").strip().lower()
    if not w:
        return None
    # Prefix must end on a word boundary: "no" is a prefix of "No, I am not",
    # not of "Not now".
    tests = [lambda o: o == w, lambda o: re.match(re.escape(w) + r"(?!\w)", o) is not None]
    if len(w) > 3:  # "no" must not match inside "now" / "know"
        tests.append(lambda o: w in o)
    for test in tests:
        hits = [opt for opt in options if test(opt.strip().lower())]
        if hits:
            # Shortest wins: "National Taiwan University" → "… (NTU)", not
            # "… of Science And Technology".
            return min(hits, key=len)
    return None


_NOT_AUTHORIZED = re.compile(
    r"\b(not|no|never|lack|don['’]?t)\b[^.;,]{0,40}\b(authori[sz]\w*|eligib\w*|rights?|permit(ted)?|legal(ly)?|entitled)\b", re.I)
_AUTHORIZED = re.compile(
    r"\b(yes|i have|i am|i['’]m|i hold|already have|currently (have|hold))\b[^.;]{0,50}"
    r"\b(authori[sz]\w*|eligib\w*|rights?|permit(ted)?|legal(ly)?|entitled|citizen|permanent resident)\b", re.I)
_NEEDS_NO_SPONSOR = re.compile(
    r"\b(not|never|don['’]?t|won['’]?t)\b[^.;,]{0,25}\b(require|need)|\bwithout\b[^.;,]{0,40}\b(sponsor|visa)|"
    r"\bno\b[^.;,]{0,15}\bsponsor", re.I)
_NEEDS_SPONSOR = re.compile(r"\b(require|need)s?\b[^.;]{0,60}\b(sponsor\w*|visa|work permit)", re.I)


def work_status_claims(option: str) -> tuple[bool | None, bool | None]:
    """What a statement option says: (authorized to work, needs sponsorship),
    None for what it leaves out. "I have the right to work … based on a valid
    work permit and do not need a company to sponsor my visa" → (True, False)."""
    if _NOT_AUTHORIZED.search(option):
        # "not authorized … without sponsorship" says nothing on top of that.
        rest = re.sub(r"\bwithout\b.*", "", option, flags=re.I)
        authorized: bool | None = False
    else:
        rest, authorized = option, True if _AUTHORIZED.search(option) else None
    if _NEEDS_NO_SPONSOR.search(rest):
        return authorized, False
    return authorized, True if _NEEDS_SPONSOR.search(rest) else None


def contradicts_work_status(option: str, authorized: bool, needs_sponsorship: bool) -> bool:
    said = work_status_claims(option)
    return any(s is not None and s != fact for s, fact in zip(said, (authorized, needs_sponsorship), strict=True))


def work_status_option(options: list[str], authorized: bool, needs_sponsorship: bool) -> str | None:
    """The one option whose statement fits the facts and says the most; None
    when two fit equally well."""
    fits = [(sum(c is not None for c in work_status_claims(o)), o) for o in options
            if not contradicts_work_status(o, authorized, needs_sponsorship)]
    best = max((n for n, _ in fits), default=0)
    top = [o for n, o in fits if n == best]
    return top[0] if best and len(top) == 1 else None


def identity_option(options: list[str], want: str) -> str | None:
    """``match_option`` for a self-identification question, where a near match is
    a false statement: the option itself, or the only one that starts with
    ``want``. "Asian" is not "Middle Eastern/West Asian" (Rocket Software, live
    2026-12-31), nor "Asian - Indian" when "Asian - Chinese" is listed too."""
    w = (want or "").strip().lower()
    if not w:
        return None
    exact = [o for o in options if o.strip().lower() == w]
    starts = [o for o in options if re.match(re.escape(w) + r"(?!\w)", o.strip().lower())]
    return exact[0] if exact else starts[0] if len(starts) == 1 else None


# A number in an option or answer: "70,000€" / "70.000" / "70 000" are one
# number (seventy thousand), not 70 and 0; "60k" is 60,000.
_AMOUNT_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[,.\u00a0 ]\d{3})+|\d+(?:\.\d+)?)\s*([kK](?![a-zA-Z]))?(?!\d)")


_UPPER_RE = re.compile(r"up to|less than|fewer than|under|below|no more than|at most|or less|or fewer|<", re.I)


_UPPER_STRICT_RE = re.compile(r"less than|fewer than|under|below|<", re.I)


_LOWER_RE = re.compile(r"\+|more than|over|above|at least|or more|or above|and above|>", re.I)


def amounts(text: str) -> list[float]:
    """Every number in ``text``, thousands separators and a ``k`` suffix read."""
    out = []
    for num, k in _AMOUNT_RE.findall(text or ""):
        if re.fullmatch(r"\d{1,3}(?:[,.\u00a0 ]\d{3})+", num):
            num = re.sub(r"[,.\u00a0 ]", "", num)
        val = float(num)
        out.append(val * 1000 if k else val)
    return out


def range_option(options: list[str], value: float) -> str | None:
    """The range option ("3-5 years", "10+", "Up to 70,000€", "70,000€ -
    80,000€", "More than 130,000€") that contains ``value``."""
    for opt in options:
        nums = amounts(opt)
        if not nums:
            continue
        if _UPPER_RE.search(opt) and len(nums) == 1:
            if value < nums[0] or (value == nums[0] and not _UPPER_STRICT_RE.search(opt)):
                return opt
        elif _LOWER_RE.search(opt) and len(nums) == 1:
            if value >= nums[0]:
                return opt
        elif len(nums) >= 2 and nums[0] <= value <= nums[1]:
            return opt
        elif len(nums) == 1 and nums[0] == value:
            return opt
    return None


def years_option(options: list[str], years: int) -> str | None:
    """Pick a range option ("0-2 years", "3-5", "10+") that contains ``years``."""
    return range_option(options, years)


_CURRENCIES = {"eur": r"€|\beur\b|euros?", "usd": r"us\$|\busd\b|(?<![a-z])\$", "gbp": r"£|\bgbp\b",
               "twd": r"\btwd\b|nt\$|\bntd\b", "chf": r"\bchf\b", "sgd": r"\bsgd\b|s\$"}


_MONTH_RE = re.compile(r"month|monthly|/\s*mo\b|\bpm\b", re.I)


_YEAR_RE = re.compile(r"year|annual|annum|yearly|/\s*yr\b|\bpa\b|\bp\.a\.", re.I)


# What may surround the amount in a pay answer: currencies, "gross", periods.
_PAY_FILLER_RE = re.compile(r"(€|\$|£|\b(eur|euros?|usd|gbp|twd|ntd|nt|chf|sgd|us|s|gross|net|"
                            r"base|salary|per|a|an|year|annual|annually|annum|yearly|yr|month|monthly|"
                            r"mo|pa|p\.a)\b|[/()\-.,\s])+", re.I)


def _currency(text: str) -> set[str]:
    return {c for c, pat in _CURRENCIES.items() if re.search(pat, text or "", re.I)}


def _period(text: str) -> str | None:
    m, y = bool(_MONTH_RE.search(text or "")), bool(_YEAR_RE.search(text or ""))
    return "month" if m and not y else "year" if y and not m else None


def pay_option(answer: str, options: list[str], label: str = "") -> str | None:
    """Map a pay answer ("50,000€", "50k EUR per year") onto a pay-range
    select. None unless the answer is just one amount (plus currency/period
    words) and its currency and period do not contradict the question's."""
    nums = amounts(answer)
    if len(nums) != 1 or _PAY_FILLER_RE.sub("", _AMOUNT_RE.sub("", answer)).strip():
        return None
    context = " ".join([label, *options])
    mine, theirs = _currency(answer), _currency(context)
    if mine and theirs and not (mine & theirs):
        return None
    mp, tp = _period(answer), _period(context)
    if mp and tp and mp != tp:
        return None
    return range_option(options, nums[0])


def yes_no(flag: bool) -> str:
    return "Yes" if flag else "No"


# CJK forms list levels by name alone (Gamania, Taiwan, live: 高中職及以下 /
# 專科 / 大學 / 碩士 / 博士): 碩士 / 修士 (and 博士前期課程, a doctorate's first,
# master's-level stage) is a master's, 大學 / 學士 a bachelor's, 副學士 an associate's.
_DEGREE_LEVELS = (("doctor", r"doctor|ph\.?\s?d|d\.?phil|博士(?!前期課程)"),
                  ("master", r"master|\bm\.?s\.?c?\b|\bm\.?a\.?\b|\bmba\b|\bm\.?eng\b|碩士|硕士|修士|"
                             r"博士前期課程"),
                  ("bachelor", r"bachelor|\bb\.?s\.?c?\b|\bb\.?a\.?\b|\bb\.?eng\b|(?<!副)學士|(?<!副)学士|"
                               r"大學|大学"),
                  ("associate", r"associate|專科|专科|副學士|副学士"),
                  # Not 高校: a university in Chinese, a high school in Japanese.
                  ("high school", r"high school|\bged\b|secondary|高中|高職"))


def degree_level(text: str) -> str | None:
    t = (text or "").lower()
    return next((lvl for lvl, pat in _DEGREE_LEVELS if re.search(pat, t)), None)


def degree_option(options: list[str], degree: str) -> str | None:
    """The one option at the profile degree's level ("Master's Degree" →
    "Masters (±18 years of education)"). None when no option, or several
    ("Master of Science" / "Master of Arts"), are at that level: never a guess.
    A list that also has the plain level ("Master Degree", PwC) gives that one,
    and the degree's own name ("Master of Science" among Marsh's 214) comes first."""
    own = next((o for o in options if o.strip().lower() == degree.strip().lower()), None)
    if own:
        return own
    level = degree_level(degree)
    hits = [o for o in options if level and degree_level(o) == level]
    if len(hits) > 1:
        hits = [o for o in hits if re.fullmatch(rf"{level}(['’]?s)?( degree)?", o.strip().lower())]
    return hits[0] if len(hits) == 1 else None
