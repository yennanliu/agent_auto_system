"""Rule answers: what the candidate profile says to a screening question (work
authorization vs sponsorship, residence, languages, years, prior employment, source). Pure.
"""
import re

from src.jobapply.core.asked import asked_text, saved_answer
from src.jobapply.core.geo import _CITIES, _US_STATE, countries_in
from src.jobapply.core.matching import split_list
from src.jobapply.core.options import _SOURCE_PREFS, yes_no

_UNKNOWN = object()


_RESIDENCE_Q = re.compile(
    r"where you (currently )?(reside|live|are (currently )?based)|"
    r"country (where |that |in which )?you (currently )?(reside|live|are (currently )?based)|"
    r"your (current )?(country of residence|place of residence|country of domicile|current location)|"
    r"\byour current (country|location)\b|"
    r"\byou(['’]re| are)? plan(ning)? to work from\b")


def _home_countries(profile: dict) -> set[str]:
    """Countries the candidate lives in, from the profile's location."""
    loc = (profile.get("location") or "").lower()
    return countries_in(loc) | {n for n, pat in _CITIES.items() if re.search(pat, loc)}


def _authorized_for(lbl: str, profile: dict):
    """Authorization the question is about, from authorized_countries.

    A question naming a country is judged against that country; a generic one
    ("…in the country for which you applied?") against the JOB's location.
    Returns True/False, None when no list was given (blanket work_authorized
    flag applies), or _UNKNOWN when the job's country can't be determined —
    then the question must stay unanswered rather than be guessed."""
    allowed = profile.get("authorized_countries") or set()
    if not allowed:
        return None
    # A country named only in a parenthetical is fine print, not the question:
    # "…eligible to work in the country where you're planning to work from?
    # (For hires inside the United States, we are not able to sponsor visas…)"
    # (Enveritas, live 2026-12-22 answered "No" for a Taiwan citizen).
    asked = re.sub(r"\([^)]*\)?", " ", lbl)
    named = countries_in(asked)
    if named:
        return named <= allowed
    # "…in the country where you currently reside / are based?", "…in your
    # country of residence?", "…to remain in your current location?", "…where
    # you're planning to work from?" are about where you live, not where the
    # job is (Grafana, Okta, GitLab: live 2026-12-22 answered "No" for a
    # Taiwan citizen living in Taiwan).
    if _RESIDENCE_Q.search(asked):
        here = _home_countries(profile)
        return (here <= allowed) if here else _UNKNOWN
    named = countries_in(lbl)
    if named:
        return named <= allowed
    jc = profile.get("job_countries")
    if jc is None:  # no job context (e.g. planning without a location)
        return None
    if "*" in jc:
        return True
    return (jc <= allowed) if jc else _UNKNOWN


def _sponsor_free(lbl: str, profile: dict) -> bool:
    """Is the country a sponsorship question is about one where the candidate
    is a citizen / permanent resident? The country is the one the question
    names, else home for a residence question or a worldwide job (worked from
    home), else the job's. False when it can't be told."""
    citizen = profile.get("citizen_countries") or set()
    if not citizen:
        return False
    asked = re.sub(r"\([^)]*\)?", " ", lbl)
    at_hand = countries_in(asked)
    if not at_hand:
        jc = profile.get("job_countries")
        if _RESIDENCE_Q.search(asked) or (jc and "*" in jc):
            at_hand = _home_countries(profile)
        else:
            at_hand = jc or set()
    return bool(at_hand) and at_hand <= citizen


# Spoken languages a question may name ("Can you speak Chinese fluently?").
# Values are the words an option or the user's list may use for that language.
_SPOKEN = {
    "english": ("english",), "chinese": ("chinese", "mandarin"), "cantonese": ("cantonese",),
    "japanese": ("japanese",), "korean": ("korean",), "spanish": ("spanish",),
    "french": ("french",), "german": ("german",), "malay": ("malay", "bahasa melayu"),
    "indonesian": ("indonesian", "bahasa indonesia"), "tamil": ("tamil",), "hindi": ("hindi",),
    "vietnamese": ("vietnamese",), "thai": ("thai",), "arabic": ("arabic",),
    "portuguese": ("portuguese",), "italian": ("italian",), "dutch": ("dutch",),
}


_LEVEL_RE = re.compile(r"\b(beginner|basic|elementary|intermediate|advanced|expert|proficient|fluent|native)\b", re.I)


_PROGRAMMING_Q = re.compile(r"programming language|coding language|languages? (are you|you are|you're) "
                            r"(familiar|proficient|comfortable)|(which|what) languages do you (code|program|write)", re.I)

# "Which of these languages are you most proficient in: Go, Ruby or Python?" says only
# "languages", but names programming ones. "Go" counts next to another, or as a list item:
# on its own it is an English word.
_PROGRAMMING_NAMED = re.compile(r"(?<![\w+#])(python|java|javascript|typescript|ruby|golang|kotlin|scala|rust|php|"
                                r"perl|c\+\+|c#|elixir|clojure|haskell|sql)(?![\w+#])", re.I)


def _asks_programming(label: str) -> bool:
    """Is a "language" question about programming languages?"""
    return bool(_PROGRAMMING_Q.search(label)
                or (re.search(r"languages?\b", label, re.I) and _PROGRAMMING_NAMED.search(label)))


def _named_programming(wanted: list[str], label: str) -> list[str]:
    """``wanted`` narrowed to the languages the question names, when it names any:
    asked "Go, Ruby or Python?", "Java" is no answer."""
    if not _PROGRAMMING_NAMED.search(label):
        return wanted
    return [w for w in wanted
            if re.search(rf"(?<![\w+#]){re.escape(w.partition(':')[0].strip())}(?![\w+#])", label, re.I)]


def _spoken_key(word: str) -> str | None:
    """Canonical key of a spoken-language name ("Mandarin" → "chinese")."""
    w = word.strip().lower()
    for key, aliases in _SPOKEN.items():
        if any(re.search(rf"\b{re.escape(a)}\b", w) for a in aliases):
            return key
    return None


def _language_options(wanted: list[str], options: list[str]) -> list[str]:
    """Options naming each wanted spoken language ("Chinese" also matches
    "Mandarin Chinese" / "Chinese (Mandarin)", never "Cantonese")."""
    picks: list[str] = []
    for want in wanted:
        key = _spoken_key(want)
        aliases = _SPOKEN.get(key or "", (want.strip().lower(),))
        hits = [o for o in options
                if any(re.search(rf"\b{re.escape(a)}\b", o.lower()) for a in aliases)
                and (key == "cantonese" or "cantonese" not in o.lower())]
        if hits:
            pick = min(hits, key=len)
            if pick not in picks:
                picks.append(pick)
    return picks


def _programming_options(wanted: list[str], options: list[str]) -> list[str]:
    """Options for each wanted programming language. An entry may carry a level
    ("Python: Advanced"); when the options pair each language with a level
    ("Java Beginner / Java Advanced") a language WITHOUT a stated level is left
    out rather than given a guessed proficiency."""
    leveled = any(_LEVEL_RE.search(o) for o in options)
    picks: list[str] = []
    for want in wanted:
        name, _, level = want.partition(":")
        name, level = name.strip().lower(), level.strip().lower()
        if not name:
            continue
        # Word-bounded so "Java" never matches "JavaScript".
        pat = re.compile(rf"(?<![\w+#]){re.escape(name)}(?![\w+#])", re.I)
        hits = [o for o in options if pat.search(o)]
        if leveled:
            if not level:
                continue
            hits = [o for o in hits if level in o.lower()]
        if hits:
            pick = min(hits, key=len)
            if pick not in picks:
                picks.append(pick)
    return picks


def location_parts(location: str) -> list[str]:
    return [p.strip() for p in (location or "").split(",") if p.strip()]


def home_country(location: str) -> str:
    """The country in "Taipei, Taiwan" / "San Francisco, CA" (a US state code,
    not a country); "" when the location names only one place."""
    parts = location_parts(location)
    if len(parts) < 2:
        return ""
    if len(parts) == 2 and _US_STATE.search(", " + parts[1]):
        return "United States"
    return parts[-1]


_MONEY_WORDS = {"eur", "euro", "euros", "usd", "gbp", "sgd", "twd", "ntd", "nt", "jpy", "pln", "chf", "cad", "aud",
                "hkd", "dollars", "per", "a", "an", "gross", "annual", "annually", "yearly", "year", "yr", "pa",
                "month", "monthly", "mo", "about", "around", "approx", "approximately"}
_CURRENCIES = {"EUR": r"€|\beuros?\b|\beur\b", "USD": r"\busd\b|\bus ?\$", "GBP": r"£|\bgbp\b",
               "SGD": r"\bsgd\b|\bs\$", "TWD": r"\btwd\b|\bntd?\b", "JPY": r"¥|\bjpy\b", "PLN": r"\bpln\b|zł",
               "CHF": r"\bchf\b", "CAD": r"\bcad\b", "AUD": r"\baud\b", "HKD": r"\bhkd\b"}
_PERIODS = {"year": r"\b(years?|yr|yearly|annual(ly)?|annum|pa)\b", "month": r"\b(months?|mo|monthly)\b",
            "hour": r"\b(hours?|hourly|hr)\b", "day": r"\b(days?|daily)\b"}


def bare_number(answer, label: str = "") -> str | None:
    """``answer`` for a field that takes digits only: "50,000€" → "50000",
    "50k EUR / year" → "50000". None when that would be a guess: a range, words
    that change the meaning ("2 weeks" for a question in months), or a currency
    or period other than the one ``label`` asks for."""
    text, asked = str(answer or "").strip().lower(), label.lower()
    found = re.findall(r"\d+(?:[.,']\d+|[ \u00a0\u202f]\d{3}(?!\d))*", text)
    if len(found) != 1:
        return None
    for names in (_CURRENCIES, _PERIODS):
        told, wanted = ({k for k, pat in names.items() if re.search(pat, t)} for t in (text, asked))
        if told and wanted and not told & wanted:
            return None
    before, after = text.split(found[0], 1)
    if re.search(r"[-–]\s*$", before):  # a negative number, or half a range
        return None
    thousands = re.match(r"k\b", after)
    rest = before + " " + (after[1:] if thousands else after)
    asked_words = set(re.findall(r"[^\W\d_]+", asked))
    if any(w not in _MONEY_WORDS and w not in asked_words for w in re.findall(r"[^\W\d_]+", rest)
           if w != "zł"):
        return None
    num = re.sub(r"[' \u00a0\u202f]", "", found[0])
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) and not num.startswith("0"):  # "50,000", "50.000"
        num = re.sub(r"[.,]", "", num)
    elif re.fullmatch(r"\d{1,3}(,\d{3})+\.\d{1,2}", num):  # "50,000.00"
        num = num.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+,\d{1,2}", num):  # "50.000,00"
        num = num.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d+,\d{1,2}", num):  # "1,5"
        num = num.replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", num):
        return None
    value = float(num) * (1000 if thousands else 1)
    return str(int(value)) if value == int(value) else str(value)


def _profile_answer(label: str, profile: dict):
    """Answers from the configurable defaults (notice period, languages,
    reason for leaving, …) and from the profile's location / authorization.
    Returns a str, a list (multi-value: languages), or None."""
    lbl = label.lower()
    plain = re.sub(r"[^a-z/ ]", "", lbl).strip()
    loc_parts = location_parts(profile.get("location", ""))

    # Bare "City" / "State" / "Country" text questions about where you are.
    if loc_parts and plain in ("city", "current city", "city of residence"):
        return loc_parts[0]
    # "San Francisco, CA": the second part is a US state code, not a country.
    us_state = len(loc_parts) == 2 and _US_STATE.search(", " + loc_parts[1]) is not None
    if loc_parts and plain in ("state", "state/province", "province", "region", "state / province"):
        if len(loc_parts) >= 3 or us_state:
            return loc_parts[1]
        # "Taipei, Taiwan" has no state: the city is the first-level division.
        return loc_parts[0]
    if loc_parts and plain in ("country", "current country", "country of residence"):
        return home_country(profile["location"]) or loc_parts[-1]

    # Spoken languages — a question naming one asks Yes/No; otherwise it wants the list.
    langs = split_list(profile.get("languages", ""))
    if not _asks_programming(lbl) and not re.search(r"language models?|\bllms?\b", lbl) \
            and re.search(r"language|speak|fluen", lbl):
        named = {k for k in _SPOKEN if any(re.search(rf"\b{re.escape(a)}\b", lbl) for a in _SPOKEN[k])}
        if named and langs:
            # Only a yes/no phrasing gets Yes/No: "Describe your English
            # language skills" is not answered "Yes".
            if re.match(r"\s*(can|do|are|is|will|would|could)\b", lbl):
                have = {_spoken_key(x) for x in langs}
                return yes_no(named <= have)
            return None
        if not named and langs and re.search(r"language", lbl):
            return langs

    if _asks_programming(lbl):
        if re.match(r"\s*(can|do|are|is|have|how|describe|rate)\b", lbl) and not _PROGRAMMING_Q.search(lbl):
            return None  # "How many years of Java…": not a request for the list
        progs = _named_programming(split_list(profile.get("programming_languages", "")), lbl)
        return progs or None

    if re.search(r"notice period|how soon can you (start|join)|when can you (start|join)|"
                 r"earliest (possible )?(start|joining)|availability to (start|join)|"
                 r"when (would|will|could|can) you be available", lbl):
        return profile.get("notice_period") or None
    if re.search(r"reasons? for (leaving|wanting to leave|looking|changing)|"
                 r"why (are you|did you|do you want to) (leave|leaving|looking|change)", lbl):
        return profile.get("reason_for_leaving") or None
    if re.search(r"convicted|criminal (offen[cs]e|record|conviction|charge)", lbl):
        # Only a question about HAVING a record. "We check criminal records —
        # do you accept this step?" asks for consent: answering it from the
        # has-a-record flag ("No") would refuse the check. Never guessed.
        if re.search(r"\b(accept|consent|agree|willing|undergo|authori[sz]e|permit us|allow us)\b", lbl):
            return None
        return yes_no(bool(profile.get("has_criminal_record")))
    if re.search(r"experience (with|in|using|of) (ai|a\.i\.|artificial intelligence|llms?|large language|"
                 r"generative|gen ?ai|machine learning)|\b(ai|llm|genai)\b.{0,40}\bexperience\b", lbl):
        return profile.get("ai_experience") or None

    # "Are you a Singapore Citizen or PR?" / "Residency status in Singapore" /
    # "Work eligibility in Singapore": a country you are not authorized to work
    # in is one you are not a citizen or resident of.
    if re.search(r"citizen|permanent resident|residency status|resident status|\bpr\b|work eligibility", lbl) \
            and not re.search(r"sponsor", lbl):  # Intel's sponsorship NOTE names "permanent resident"
        named = countries_in(lbl)
        allowed = profile.get("authorized_countries") or set()
        if named and allowed and not (named <= allowed):
            return "No"
        return None
    # "Are you located in Singapore?" — compared with where you are based.
    m = re.search(r"\b(are you|do you) (currently )?(located|based|living|live|residing|reside) in\b", lbl)
    if m and countries_in(lbl) and loc_parts:
        here = countries_in(profile.get("location", "")) | {
            n for n, pat in _CITIES.items() if re.search(pat, profile.get("location", "").lower())}
        return yes_no(countries_in(lbl) <= here)
    # Not inside a sponsorship NOTE ("…work visas specific to their current
    # employer…", Intel): that question is a yes/no, not "who employs you".
    if re.search(r"(currently|last) employed|current (employer|company)|where (do|did) you (currently )?work|"
                 r"(which|what) company do you (currently )?work (at|for)", lbl) \
            and not re.search(r"sponsor|visa", lbl):
        return (profile.get("employment") or {}).get("company") or None
    return None


# Profile-URL fields ("LinkedIn", "What is your GitHub URL?", "Please share your
# LinkedIn profile") vs questions that only mention a site ("Why GitHub?",
# "Share 2-3 contributions (GitHub PRs)"). One test for rule_answer and
# standard_for_label, so the two can never disagree.
_URL_SITES = (("linkedin", r"linkedin"), ("github", r"github"),
              ("website", r"website|portfolio|personal site|blog"))


_CONTENT_Q = re.compile(r"\b(why|describe|explain|tell us|walk us|examples?|contributions?|"
                        r"pull requests?|prs|projects?)\b")


_URL_WORDS = re.compile(r"\b(url|urls|profile|link|links|handle|username|page|account)\b")


def profile_url_field(label: str) -> str | None:
    """"linkedin" / "github" / "website" when the label names that profile-URL
    field, None for anything else — including questions that mention the site."""
    t = re.sub(r"[*:✱?]", "", (label or "").lower()).strip()
    t = re.sub(r"\s*\((optional|required)\)$", "", t)
    # Workday in CJK locales: "Given Name - Western Script" is the romanised
    # name (the profile's); the "Local Script" one isn't, so it stays unmapped.
    t = re.sub(r"\s*[-–(]\s*western script\)?$", "", t)
    site = next((name for name, pat in _URL_SITES if re.search(pat, t)), None)
    if site is None or _CONTENT_Q.search(t):
        return None
    return site if len(t.split()) <= 3 or _URL_WORDS.search(t) else None


_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20}


_YEARS_Q = re.compile(r"\b(do|does|have|has) you (have|possess|got)\b.{0,25}?\b(?:at least |over |more than |a minimum of )?"
                      r"(\d{1,2}|" + "|".join(_NUM_WORDS) + r")\b\s*(?:\(\s*\d{1,2}\s*\)\s*)?\+?\s*(?:or more\s*)?years?\b")


# Words of a "how many years…?" question that don't name a skill.
_YEARS_GENERIC = set("""how many years year yrs have has had you do does did of experience experienced
    with in using used the a an and or more at least over than minimum total overall professional
    relevant work working industry software engineering engineer development developer developing
    product programming full stack fullstack full-stack backend back-end your plus number possess got
    what is are career commercial hands-on hands on paid post-graduate post graduation
    do you have""".split()) | set(_NUM_WORDS)


def _skill_specific(lbl: str) -> bool:
    """True when a years question names a skill, tool or domain ("…with C#",
    ".NET development", "leading teams") rather than general software work."""
    words = re.findall(r"[a-z0-9#+.]+(?:-[a-z]+)?", lbl.lower())
    return any(w.strip(".") not in _YEARS_GENERIC and not w.strip(".").isdigit()
               for w in words if w.strip("."))


def _years_required(lbl: str) -> int | None:
    """N in a yes/no "Do you have N (or more) years of …?" question, else None."""
    m = _YEARS_Q.search(lbl)
    if not m:
        return None
    n = m.group(3)
    return int(n) if n.isdigit() else _NUM_WORDS[n]


# "employed, or otherwise engaged, by an Asana entity" (Asana, live): unread, it
# went to the LLM, which claimed the candidate had worked there.
_OR_ENGAGED = r"(?:,? or (?:otherwise |previously )?(?:engaged|contracted|retained),?)?"


# "worked at or consulted for GitLab" (GitLab, live): the second verb is skipped.
_PRIOR_AT = re.compile(r"\b(?:worked|employed|employee|contractor|contracted|intern)" + _OR_ENGAGED
                       + r"\s+(?:for|at|by|with|of)\s+"
                       r"(?:or\s+(?:consulted|contracted|worked|interned)\s+(?:for|at|by|with)\s+)?(.{1,60})")
# "Are you a former Genesys employee, intern, or contractor?" (Genesys, live):
# the name sits between the two words, so it is compared like any other target.
_FORMER_X = re.compile(r"\b(?:former|previous|past)\s+(.{1,40}?)\s+(?:employee|intern|contractor)\b")


_US_TARGET = re.compile(r"(us|our|this|the company|the organi[sz]ation|here)\b")


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


_WITHIN = re.compile(r"\b(?:within|in|during|over) the (?:past|last)\b|\b(?:past|last) \S+ (?:months?|years?)\b")


def _worked_there(lbl: str, profile: dict) -> bool | None:
    """Is the employer the question means one the candidate has worked for
    (``past_employers``)? Binance's own form got "No" from a former employee (live
    2026-12-22). None: yes, but the question is about a period we can't judge."""
    past = {_norm(clean_company_name(p)) for p in profile.get("past_employers") or ()} - {""}
    if not past or re.search(r"\b(relatives?|family|spouse|partner|friends?)\b", lbl):
        return False
    m = _PRIOR_AT.search(lbl) or _FORMER_X.search(lbl)
    target = m.group(1).strip() if m else ""
    if m and not _US_TARGET.match(target):
        target = re.sub(r"^(?:any|a|an|the|one of)\s+(?:of\s+)?", "", target, flags=re.I)
        words = [_norm(re.sub(r"['’]s$", "", w)) for w in target.split()]
        there = any("".join(words[:n]) in past for n in (1, 2, 3))
    else:
        there = any(_norm(clean_company_name(n)) in past for n in company_names(profile))
    return (None if _WITHIN.search(lbl) else True) if there else False


def _prior_employment(lbl: str, profile: dict):
    """ "Have you worked for <X> before?" is "No" when X is the hiring company,
    which is the question's usual meaning. When the job's company is known
    (``job_company``) and X is someone else ("…employed by Epic Systems",
    "…by a State government") it is a fact about the person: never guessed."""
    worked = _worked_there(lbl, profile)
    if worked is not False:
        return "Yes" if worked else None
    names = company_names(profile)
    m = _PRIOR_AT.search(lbl)
    if m is None:
        former = _FORMER_X.search(lbl)
        if former is not None:
            if not names:
                return None  # "a former government employee": about the person
            m = former
    if not names or m is None:
        return "No"
    target = m.group(1).strip()
    if _US_TARGET.match(target):
        return "No"
    # The whole name, as its first one to three words ("3M or a subsidiary",
    # "Metropolitan Hospital"): never a prefix, or "a state government" would
    # pass for "acme".
    # "…employed by any Micron company": a leading determiner isn't the name.
    target = re.sub(r"^(?:any|a|an|the|one of)\s+(?:of\s+)?", "", target, flags=re.I)
    words = [_norm(re.sub(r"['’]s$", "", w)) for w in target.split()]
    for name in names:
        # "…employed by WD?" at Western Digital: the company's initials.
        parts = re.findall(r"[a-z0-9]+", name.lower())
        if len(parts) > 1 and words and words[0] == "".join(w[0] for w in parts):
            return "No"
        # "…worked for Lloyds Banking Group?" where the job only says "lbg" (its
        # Workday tenant, live). Three letters at least: two match by accident.
        short = _norm(name)
        if len(short) >= 3 and short == "".join(w[:1] for w in words[:len(short)]):
            return "No"
        # The target lost its "the" above, and people drop "Company"/"Inc": "…employed
        # by Clorox Company?" at The Clorox Company, "…at The Trade Desk?" (both live).
        bare = re.sub(r"^the\s+", "", name, flags=re.I)
        spelled = {_norm(n) for n in (name, bare, clean_company_name(bare)) if n}
        if any("".join(words[:n]) in spelled for n in (1, 2, 3)):
            return "No"
    return None


_LEGAL_SUFFIX = re.compile(r"[,.]?\s+(ltd|limited|inc|incorporated|llc|corp|corporation|co|company|gmbh|"
                           r"plc|s\.?a|b\.?v|pte|pty|ag|k\.?k|sdn bhd|bhd)\.?$", re.I)


def clean_company_name(name: str) -> str:
    """A legal entity name as people write the company: "0027 Applied
    Materials Taiwan, Ltd" → "Applied Materials" (no leading entity code,
    legal suffix or trailing country)."""
    t = re.sub(r"^\s*[\d-]+\s+", "", name or "").strip()
    for _ in range(3):
        t = _LEGAL_SUFFIX.sub("", t).strip().rstrip(",")
        words = t.split()
        if len(words) > 1 and countries_in(words[-1].lower()):
            t = " ".join(words[:-1])
    return t.strip()


def company_names(profile: dict) -> list[str]:
    """The hiring company's names: ``job_company`` and its aliases (on Workday
    the tenant "amat" and the employer "Applied Materials")."""
    names = [profile.get("job_company") or "", *(profile.get("job_company_aliases") or ())]
    return [n for n in dict.fromkeys(n.strip() for n in names) if n]


_LOCATED_IN_JOB_Q = re.compile(
    r"\b(are you|do you) (currently )?(located|based|living|live|residing|reside) in\b.{0,60}?"
    r"\b(location|country|countries|country\(s\)|city|region) (where|in which|that) (the |this )?"
    r"(job|role|position|opening)")


def _work_question(lbl: str) -> tuple[bool, bool]:
    """Does the question mention (sponsorship, authorization to work)?"""
    # "Will you require a work permit…" is a sponsorship question, not "do you
    # have the right to work" — opposite answers.
    # A sponsorship note in parentheses is fine print, not what is asked
    # ("…eligible to work where you're planning to work from? (…we are not able
    # to sponsor visas…)" — Enveritas), unless it qualifies the question
    # ("…authorized to work in the U.S. (without sponsorship)?").
    sponsor = re.search(r"sponsor|visa|(require|need)\b.*\bwork permit", re.sub(r"\([^)]*\)?", " ", lbl)) \
        or re.search(r"\bwithout\b[^.?]{0,40}\b(sponsor|visa)", lbl)
    auth_q = re.search(r"authori[sz]ed|eligible to work|legally (able|permitted|allowed)|"
                       r"right to work|work permit", lbl)
    # "Are you party to an agreement that restricts your right to work for us?"
    # is a non-compete question, not work authorization (Western Digital, live).
    if re.search(r"restrict|non-?compete|non-?solicit", lbl):
        return False, False
    return bool(sponsor), bool(auth_q)


def _work_facts(lbl: str, profile: dict) -> tuple[bool, bool] | None:
    """(authorized, needs sponsorship) in the country the question is about;
    None when that country can't be told."""
    ok = _authorized_for(lbl, profile)
    if ok is _UNKNOWN:
        return None
    # Not authorized in the country at hand means "not authorized there" and
    # "would need sponsorship there" — never the blanket flags.
    needs = bool(profile.get("needs_sponsorship")) if ok is not False else True
    jc = profile.get("job_countries") or set()
    if ok is True and _RESIDENCE_Q.search(lbl) and "*" not in jc \
            and not (jc & _home_countries(profile)):
        # Asked about where you live, for a job in another country: the
        # needs_sponsorship flag is about the job's country, not home.
        # (A job at home keeps it: authorized now on a visa can still
        # need sponsorship later — Intel / F-1.)
        needs = False
    if needs and _sponsor_free(lbl, profile):
        # A citizen / permanent resident of the country at hand never needs
        # sponsorship there — nor for a worldwide-remote job done from home
        # (Enveritas, live 2026-12-22: "Yes - I will require sponsorship"
        # for a Taiwan citizen on a "Global - Remote Work" job).
        needs = False
    authorized = bool(profile.get("work_authorized", True)) if ok is None else ok
    return authorized, needs


def work_status(label: str, profile: dict) -> tuple[bool, bool] | None:
    """``_work_facts`` when ``label`` asks about authorization or sponsorship."""
    lbl = asked_text(label).lower()
    if re.search(r"\bcitizen\b|permanent resident|green card|asylee|refugee", lbl) and "sponsor" not in lbl:
        return None
    return _work_facts(lbl, profile) if any(_work_question(lbl)) else None


def rule_answer(label: str, profile: dict):
    """Heuristic answer for a custom question label, or None when unsure. The
    caller maps the answer onto a select's options when the field is a select.
    A list means several values (spoken / programming languages)."""
    # The rules see only what is asked, never the label's fine print.
    return _answer_asked(asked_text(label), profile)


def _answer_asked(label: str, profile: dict):
    lbl = label.lower()
    # "Have you applied … with Micron before?" — asked of the hiring company,
    # the ledger knows the answer; it overrides a saved "No" written before
    # the first application there (Micron, live 2026-11-24).
    if re.search(r"\bapplied\b.*\b(previous|before|in the past|prior)\b|previously applied", lbl):
        mine = {_norm(c) for c in profile.get("applied_companies") or ()}
        if mine and any(_norm(n) in mine for n in company_names(profile)):
            return "Yes"
    # "Are you located in and willing to work in the location where the job is
    # posted?" is a fact about where you live: no keyword answer ("willing to
    # work: Yes") may override it (CircleCI, live 2026-12-22 answered "Yes").
    if _LOCATED_IN_JOB_Q.search(lbl):
        jc = profile.get("job_countries")
        here = _home_countries(profile)
        if jc is None or not here:
            return None
        if "*" in jc:
            return "Yes"
        return yes_no(bool(jc) and here <= jc) if jc else "__skip__"
    own = saved_answer(label, profile.get("extra_answers"))
    home = _home_countries(profile)
    if own == "Yes" and "sponsor" in lbl and _RESIDENCE_Q.search(lbl) and not countries_in(lbl) \
            and home and home <= (profile.get("citizen_countries") or set()) \
            and not saved_answer(label, [(k, a) for k, a in profile["extra_answers"] if _RESIDENCE_Q.search(k.lower())]):
        # A saved "require sponsorship: Yes" is about the job's country. In your
        # own, as a citizen, you never need it ("…a visa to remain in your
        # current location?": SplitMetrics, found before submitting 2027-01-02).
        return "No"
    if own is not None:
        return own
    prof = _profile_answer(label, profile)
    if prof:
        return prof
    site = profile_url_field(label)
    if site == "linkedin":
        return profile.get("linkedin_url") or None
    if site == "github":
        return profile.get("github_url") or None
    if site == "website":
        return profile.get("website_url") or profile.get("github_url") or None
    # "Are you a citizen / lawful permanent resident of the U.S.…? (if you only
    # hold a temporary visa, check No)" is about citizenship, not sponsorship:
    # _profile_answer already said all it can (Western Digital, live).
    if re.search(r"\bcitizen\b|permanent resident|green card|asylee|refugee", lbl) \
            and not re.search(r"sponsor", lbl):
        return None
    sponsor, auth_q = _work_question(lbl)
    if sponsor or auth_q:
        facts = _work_facts(lbl, profile)
        if facts is None:
            return "__skip__"
        authorized, needs = facts
        if not authorized and re.search(r"\b(have|hold|possess)\b[^?.]{0,20}\bvisa\b", lbl) \
                and not re.search(r"sponsor", lbl):
            # "Do you have a visa to support your right to work in the UK?" is
            # not "do you need one" (Runna, found before submitting 2027-01-02).
            return "No"
        # "Will you require sponsorship…" asks about sponsorship; "Are you
        # authorized to work … without sponsorship?" about authorization.
        if sponsor and "without" not in lbl and re.search(r"\b(require|need|will you|do you)\b", lbl):
            return yes_no(needs)
        if auth_q:
            return yes_no(authorized and not (sponsor and needs))
        # Mentions a visa but asks neither: "Have you ever been on a J-1 or J-2
        # exchange visitor visa?" (Intel, live) is a fact about the person.
        return None
    if re.search(rf"(worked|employed){_OR_ENGAGED} (for|at|by)\b.*\b(before|previously|in the past)|"
                 r"previously,? (worked|employed|been (directly )?employed)|"
                 r"(former|previous|past) (\S+ ){0,4}employee|"
                 r"ever (worked|been employed)", lbl):
        return _prior_employment(lbl, profile)
    # "…are you an existing HP employee?" (HP, Workday): asked about the hiring
    # company, it's "No" when the profile's current employer is someone else.
    m = re.search(r"\bare you (?:an? )?(?:existing|current) (.{1,30}?) ?employee", lbl)
    if m:
        names = {_norm(n) for n in company_names(profile)}
        current = _norm((profile.get("employment") or {}).get("company") or "")
        named = _norm(m.group(1))
        if names and (named in names or named == "") and current and current not in names:
            return "No"
        return None
    # "Are you referred to this job by a Micron employee?" too (Workday, Micron).
    if re.search(r"were you referred|are you referred|referred (to [\w ]{1,30} )?by|referral", lbl):
        return "No"
    if re.search(r"how (did )?you (first )?(hear|heard|find|found|learn|learned|came across)|"
                 r"where did you (hear|find|learn|see)", lbl):
        return "__source__"  # we found it on the employer's own job board
    # "Which university are you attending / did you last attend?" — the
    # highest-degree school from the profile (a select maps it onto its list).
    if re.search(r"(which|what) (university|college|school)|name of (the |your )?(university|college|school)|"
                 r"(university|college|school) (did|do) you (attend|graduate)", lbl):
        return (profile.get("education") or {}).get("school") or None
    # G-Research, live 2026-12-04: "What year did you graduate your highest
    # form of study?" / "Which subject did you study in your highest form of
    # study?" / "What was your highest level of study?" — year and subject
    # first, since both also name the "highest form of study".
    edu = profile.get("education") or {}
    if re.search(r"(what|which) year did you graduate|graduation year|year of (your )?graduation", lbl):
        return edu.get("end_year") or None
    if re.search(r"(which|what) (subject|field|discipline|major) did you study|"
                 r"\b(your|what|which) (major|field of study|area of study)\b", lbl):
        return edu.get("discipline") or None
    if re.search(r"(highest|what) (level of )?(degree|education)|highest (level|form) of (study|education)", lbl):
        return edu.get("degree") or None
    # "Do you have seven (7) / 5+ / at least 3 years of …?" is a yes/no about
    # the candidate's experience: compare with the profile's years, truthfully.
    # The profile knows total years only: for a skill ("…with C#", "…used
    # SQL") it can truthfully say "No" to "N years?" when the total is less,
    # and nothing more (Experian, live: "8-12 years" of C# was a guess).
    years = int(profile.get("years", 0) or 0)
    need = _years_required(lbl)
    if need is not None:
        if _skill_specific(lbl):
            return "No" if years < need else None
        return yes_no(years >= need)
    if re.search(r"how many years|years of (professional |relevant |work )?experience", lbl):
        return None if _skill_specific(lbl) else str(profile.get("years", 3))
    # "Last drawn / current salary" is a fact about the past, not the expectation.
    if re.search(r"(current|last|previous|present|most recent)( drawn)?( (annual|monthly|gross|total))*( base)?"
                 r" (salary|compensation|pay)|"
                 r"last drawn", lbl) and not re.search(r"expect", lbl):
        return profile.get("current_salary") or None
    if re.search(r"salary|compensation|pay expectation|expected pay", lbl):
        return profile.get("salary") or None
    if re.search(r"(where|which (city|country)).*(located|based|live|reside|intend to work|work from)|"
                 r"current (location|city)|city of residence|country of residence|residential area", lbl):
        return profile.get("location") or None
    if re.search(r"preferred (first )?name", lbl):
        return profile.get("first_name") or None
    if re.search(r"full (legal )?name|legal name", lbl):
        return f"{profile.get('first_name', '')} {profile.get('last_name', '')}".strip() or None
    # A factual question about the candidate's past ("Have you signed an
    # agreement with a previous employer containing a non-compete…?") is NOT
    # a consent box — answering it "Yes / I agree" states a falsehood.
    factual = re.search(r"\b(have|has|had|did|were|was|are|is) you\b.{0,60}\b(sign(ed)?|enter(ed)?( into)?|"
                        r"executed|bound by|party to|subject to|agreed to)\b", lbl) \
        and not re.search(r"\b(terms|conditions|privacy|policy|notice|statement)\b", lbl)
    # ↑ "Have you read and agreed to the terms?" is a consent box, not a fact.
    if not factual and re.search(r"consent|acknowledge|agree|privacy|certify|attest|confirm that|terms|"
                                 r"i understand", lbl):
        return "__agree__"
    return None


def company_site_option(options: list[str], profile: dict) -> str | None:
    """"How did you hear?": the option naming the hiring company's own site
    ("Cadence.com", "Applied Materials Corporate Website"), which is where the
    job was found. Never one that merely names the company ("I currently work
    at/for Applied Materials", "Former Employee")."""
    for name in company_names(profile):
        n = re.escape(name.strip())
        for o in options:
            if re.search(rf"^\s*{n}\.(com|io|co)\b|\b{n}\b.*\b(web ?site|careers?|site|portal)\b", o, re.I) \
                    and not re.search(r"\b(work|employee|referr|former)", o, re.I):
                return o
    return None


def company_source_option(options: list[str], profile: dict) -> str | None:
    """The company's own site ("Cadence.com", "PayPal Career site") or a
    generic company career site ("Company Career Site"), nothing broader."""
    return company_site_option(options, profile) \
        or next((o for o in options if re.search(_SOURCE_PREFS[0], o, re.I)
                 and not re.search(r"\b(work|employee|referr|former|recruit)", o, re.I)), None)


def source_option(options: list[str], profile: dict) -> str | None:
    """"How did you hear?", most truthful first (the job was found on the
    employer's own board): the company's own site ("Cadence.com"), a generic
    company career site, then a category named after the company that may
    hold its site ("Adobe Source" > "Adobe.com"); never a recruiter /
    employee / referral one ("Trend Micro Recruiter")."""
    hit = company_site_option(options, profile)
    if hit:
        return hit
    hit = next((o for o in options if re.search(_SOURCE_PREFS[0], o, re.I)), None)
    if hit:
        return hit
    for name in company_names(profile):
        for o in options:
            if re.match(rf"\s*{re.escape(name.strip())}\b", o, re.I) \
                    and not re.search(r"\b(work|employee|referr|former|recruit|know)", o, re.I):
                return o
    return None
