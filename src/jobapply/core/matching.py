"""Which listings a run wants: keyword / role-alias title matching, location and remote-scope
matching, employment-type normalisation, ``ListingFilter`` and source interleaving. Pure.
"""
import re

# ── title / location matching ────────────────────────────────────────────────

def split_list(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[,\n;]", text or "") if s.strip()]


# Role shorthand people type vs. what job titles actually say. A keyword equal
# to a key is replaced by its phrases (any of which may match).
ROLE_ALIASES = {
    "swe": ("software engineer", "software developer", "software development engineer"),
    "sde": ("software development engineer", "software engineer", "software developer"),
    "be": ("backend", "back end", "back-end"),
    "fe": ("frontend", "front end", "front-end"),
    "fullstack": ("full stack", "fullstack", "full-stack"),
    "sre": ("site reliability", "reliability engineer"),
    "devops": ("devops", "dev ops", "platform engineer", "infrastructure engineer"),
    "ml": ("machine learning", "ml engineer", "ai engineer"),
    "mle": ("machine learning engineer", "ml engineer"),
    "de": ("data engineer",),
    "ds": ("data scientist",),
    "em": ("engineering manager",),
    "pm": ("product manager",),
}


def expand_keywords(keywords: list[str]) -> list[str]:
    out: list[str] = []
    for kw in keywords:
        for phrase in ROLE_ALIASES.get(kw.strip().lower(), (kw,)):
            if phrase not in out:
                out.append(phrase)
    return out


def phrase_in(phrase: str, title: str) -> bool:
    # Every word must START a word in the title: "engineer" hits "engineering",
    # but "ai" no longer hits "maintain".
    return all(re.search(r"\b" + re.escape(w), title) for w in phrase.lower().split())


def match_title(title: str, location: str, keywords: list[str], locations: list[str]) -> bool:
    """Title matches ANY keyword phrase (every word of that phrase starts a word
    in the title, case-insensitive; role shorthand like "SWE" is expanded via
    ROLE_ALIASES) and location matches ANY location substring. Empty lists match
    everything."""
    title = (title or "").lower()
    loc = (location or "").lower()
    if keywords and not any(phrase_in(kw, title) for kw in expand_keywords(keywords)):
        return False
    if locations and not any(lc.lower() in loc for lc in locations):
        return False
    return True


def title_excluded(title: str, exclude: list[str]) -> str:
    """The exclusion phrase ``title`` matches, or "": the
    title names every word of the phrase. Unlike a keyword, the words are
    whole words: "manager" drops "Engineering Manager, Platform" and "Manager,
    Software Engineering", not "Engineer, Management Platform"."""
    t = (title or "").lower()
    for phrase in exclude:
        words = phrase.lower().split()
        if words and all(re.search(r"\b" + re.escape(w) + r"\b", t) for w in words):
            return phrase
    return ""


# ── job type / remote scope (board listings) ────────────────────────────────

# The one set every board's job-type labels map onto.
EMPLOYMENT_TYPES = ("full_time", "part_time", "contract", "freelance", "internship",
                    "temporary", "other")


# Board labels, as seen live (Himalayas "Contractor", Jobicy "part-time",
# Remotive "full_time", Seek "Contract/Temp", Arbeitnow "parttime fixed term",
# "Unbefristeter arbeitsvertrag", "Selbstständiger / freelancer", …). Matched on
# the label lower-cased with -, _ and / turned into spaces. Labels that only
# say seniority ("Experienced", "berufserfahren", "Mid") match nothing.
_PERMANENT = re.compile(r"\bunbefristet|\bindefinite\b|ind[ée]termin[ée]e|\bcdi\b|\bpermanent\b|\bperm\b")


_TYPE_RULES = (
    ("full_time", re.compile(r"\bfull ?time\b|\bfulltime\b|\bvollzeit\b|\bemployee\b")),
    ("part_time", re.compile(r"\bpart ?time\b|\bparttime\b|\bteilzeit\b|\bwerkstudent|\bworking student\b"
                             r"|\bmini ?job\b|\bcasual\b")),
    ("contract", re.compile(r"\bcontract(or|ors)?\b|\bfixed term\b|(?<!un)\bbefristet|\bcdd\b"
                            r"|\bc2c\b|\bb2b\b")),
    ("freelance", re.compile(r"\bfreelance(r)?\b|\bselbstst[äa]ndig|\bfreiberuf")),
    ("internship", re.compile(r"\bintern(ship)?\b|\bapprentice(ship)?\b|\bpraktikum\b|\btrainee\b")),
    ("temporary", re.compile(r"\btemp(orary)?\b|\bseasonal\b")),
    ("other", re.compile(r"\bvolunteer\b|^other$")),
)


# Title words that name a type ("Inside Sales Contractor", "Backend Engineer
# (Contract)", "Fractional CTO - Part-time"). A bare "Contract" only counts set
# apart at the end or after a separator, so "Contract Manager" is not one.
_TITLE_TYPES = (
    ("contract", re.compile(r"\bcontractor\b|(?:^|[(\[|,/–—-])\s*contract\b(?:\s+(?:role|position|basis))?"
                            r"\s*(?:[)\]|,/–—-]|$)|\scontract\s*$")),
    ("freelance", re.compile(r"\bfreelance(r)?\b")),
    ("part_time", re.compile(r"\bpart[ -]?time\b|\bwerkstudent")),
    ("internship", re.compile(r"\binternship\b|\bintern\b(?!al)")),
)


# What people type in the filter field, beyond the canonical names.
_TYPE_INPUT = {"ft": "full_time", "pt": "part_time", "contractor": "contract",
               "freelancer": "freelance", "gig": "freelance", "intern": "internship",
               "temp": "temporary"}


def normalize_job_types(labels, title: str = "") -> list[str]:
    """The canonical types (``EMPLOYMENT_TYPES``) a listing's board labels and
    title words name, in canonical order; ``[]`` when nothing says (unknown).
    A label can name several ("parttime fixed term" = part_time + contract)."""
    found: set[str] = set()
    for raw in labels or ():
        text = re.sub(r"[-_/]+", " ", str(raw).lower()).strip()
        if not text:
            continue
        hits = {t for t, rx in _TYPE_RULES if rx.search(text)}
        if _PERMANENT.search(text):
            # "Indefinite contract", "Unbefristeter arbeitsvertrag", "parttime
            # permanent": not a fixed-term job ("contract" there is the document),
            # full-time unless the label says part-time.
            hits -= {"contract", "temporary"}
            hits = hits or {"full_time"}
        found |= hits
    low = (title or "").lower()
    found.update(t for t, rx in _TITLE_TYPES if rx.search(low))
    return [t for t in EMPLOYMENT_TYPES if t in found]


def parse_employment_types(text: str) -> tuple[list[str], list[str]]:
    """(canonical types, entries not understood) from the filter field,
    e.g. "contract, part-time, Freelancer"."""
    types: list[str] = []
    unknown: list[str] = []
    for entry in split_list(text):
        key = re.sub(r"[\s/-]+", "_", entry.lower())
        hit = [key] if key in EMPLOYMENT_TYPES else \
            [_TYPE_INPUT[key]] if key in _TYPE_INPUT else normalize_job_types([entry])
        if not hit:
            unknown.append(entry)
        types.extend(t for t in hit if t not in types)
    return types, unknown


# Scope words that mean "hire from anywhere", and the region names boards use
# for the same place. A wanted entry matches a scope entry when it, or one of
# its aliases, appears there as a whole word.
# (Not ``_ANYWHERE``: that name is the answer rules' region pattern further down.)
_SCOPE_ANYWHERE = re.compile(r"\b(worldwide|anywhere|global|globally|international)\b", re.I)


_SCOPE_ALIASES = {
    "asia": ("asia", "apac", "asia pacific", "asia-pacific"),
    "apac": ("apac", "asia", "asia pacific", "asia-pacific"),
    "europe": ("europe", "eu", "emea", "european"),
    "eu": ("eu", "europe", "emea"),
    "emea": ("emea", "europe", "eu"),
    "americas": ("americas", "latam", "latin america", "north america", "south america"),
    "latam": ("latam", "latin america", "south america"),
    "us": ("us", "usa", "united states"),
    "usa": ("usa", "us", "united states"),
    "uk": ("uk", "united kingdom"),
}


def scope_matches(scope: list[str], wanted: list[str]) -> bool:
    """Whether a remote job whose hire locations are ``scope`` can hire in any
    of ``wanted``. An empty scope (not stated) and a worldwide one always match,
    as does an empty ``wanted`` (no filter)."""
    if not wanted or not scope:
        return True
    text = " | ".join(scope).lower()
    if _SCOPE_ANYWHERE.search(text):
        return True
    for w in wanted:
        w = w.strip().lower()
        if any(re.search(r"\b" + re.escape(a) + r"\b", text) for a in _SCOPE_ALIASES.get(w, (w,))):
            return True
    return False


class ListingFilter:
    """The job-type / remote-scope filter for board listings (discovery
    sources). Empty = no filtering. Pasted board / job URLs are not affected."""

    def __init__(self, employment_types=(), remote_scope=(), include_unknown_type: bool = True):
        self.employment_types = tuple(employment_types)
        self.remote_scope = tuple(s for s in remote_scope if s.strip())
        self.include_unknown_type = bool(include_unknown_type)

    @property
    def active(self) -> bool:
        return bool(self.employment_types or self.remote_scope)

    def reject(self, types: list[str], scope: list[str], onsite: bool = False) -> str:
        """"" to keep the listing, else "type" or "scope" (why it was dropped)."""
        if self.employment_types:
            if types and not set(types) & set(self.employment_types):
                return "type"
            if not types and not self.include_unknown_type:
                return "type"
        if self.remote_scope and (onsite or not scope_matches(scope, list(self.remote_scope))):
            return "scope"
        return ""


NO_FILTER = ListingFilter()


def interleave(groups: list[list[dict]]) -> list[dict]:
    out, i = [], 0
    while any(i < len(g) for g in groups):
        out.extend(g[i] for g in groups if i < len(g))
        i += 1
    return out
