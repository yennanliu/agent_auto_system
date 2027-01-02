"""A job-tailored, plain-text résumé for forms that accept a pasted one.

Greenhouse forms offer "Enter manually" beside the résumé upload (the
``resume_text`` field). With ``tailor_resume`` on, the planner asks the run's
``tailor(job_data) -> str`` for the candidate's résumé rewritten toward that
job's description and pastes it instead of uploading the file.

Résumé text comes from pypdf (or .txt / .md); a PDF without a text layer is
transcribed once per run by the run's LLM when it can read PDFs.

Every failure falls back to the original behaviour — upload the file: no
readable résumé text, no job description, an LLM error, or an answer that fails
``accept()`` (too short, or states a number the original résumé doesn't).
"""
import html
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher

from src.jobapply.tools.ats_common import off_loop

MAX_JD_CHARS = 6000
MAX_RESUME_CHARS = 12000
MIN_JD_CHARS = 200      # less than this left after strip_boilerplate → keep the posting whole


def _normalize(text: str) -> str:
    # NFKC folds the ligature glyphs PDFs often extract (ﬂ ﬁ ﬀ → fl fi ff):
    # left in, "airﬂow" misses an ATS keyword search for "airflow".
    text = unicodedata.normalize("NFKC", text or "")
    lines = (re.sub(r"[ \t ]+", " ", ln).strip() for ln in (text or "").splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _shredded(text: str) -> bool:
    """Extraction came out (nearly) one word per line — not readable prose."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return len(lines) >= 40 and sum(len(ln.split()) for ln in lines) / len(lines) < 2.5


def load_resume_text(path: str) -> str:
    """Plain text of a .txt / .md / .pdf résumé; "" when it can't be read.
    Not truncated — a résumé over ``MAX_RESUME_CHARS`` is the caller's call."""
    ext = os.path.splitext(path or "")[1].lower()
    try:
        if ext in (".txt", ".md"):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        elif ext == ".pdf":
            from pypdf import PdfReader
            pages = PdfReader(path).pages
            text = "\n".join(p.extract_text() or "" for p in pages)
            if _shredded(text):
                # Some exporters (Canva, Google Docs) place every word as its own
                # text run: plain extraction puts one word per line. Layout mode
                # rebuilds the lines from glyph positions.
                text = "\n".join(p.extract_text(extraction_mode="layout") or "" for p in pages)
        else:
            return ""
    except Exception:  # noqa: BLE001 — unreadable → caller uploads the file instead
        return ""
    return _normalize(text)


def job_description(job_data: dict) -> str:
    """The posting's description as plain text (the Greenhouse API returns it
    as entity-escaped HTML)."""
    raw = html.unescape(job_data.get("content") or "")
    raw = re.sub(r"<\s*(br|/p|/ul|/ol|/h\d|/div)[^>]*>", "\n", raw, flags=re.I)
    raw = re.sub(r"<\s*li[^>]*>", "\n- ", raw, flags=re.I)
    return strip_boilerplate(_normalize(html.unescape(re.sub(r"<[^>]+>", " ", raw))))[:MAX_JD_CHARS]


# Sections of a posting that describe the employer, not the job: every word in
# them is noise for keyword planning ("Salary", "Seattle", "Maternity") and they
# push the real requirements past MAX_JD_CHARS.
_BOILER_HEADING = re.compile(
    r"^(?:about (?:us|the company|(?!you\b|the\b|this\b|your\b)\S+)|who we are|"
    r"our (?:story|mission|values|commitment|benefits|culture|investors)|"
    r"(?:benefits|perks|compensation|pay|salary|equity)\b.*|what we offer.*|"
    r"why (?:join|work)\b.*|equal (?:employment )?opportunit.*|"
    r"(?:pay|salary|compensation) (?:range|transparency).*|annual base salary.*|"
    r"(?:office |available |preferred )?locations?\b.*|hours (?:&|and) location|how to apply|"
    r"(?:our )?(?:hiring|interview) process|(?:applicant |candidate )?privacy.*|"
    r"diversity\b.*|accommodations?|learn more about us|what makes .* special\??)\s*:?$",
    re.I)
# A heading that starts (or resumes) the part about the job itself.
_ROLE_HEADING = re.compile(
    r"\b(?:role|job|position|responsibilit\w*|requirements?|qualifications?|you|you'll|"
    r"your|skills?|experience|nice[- ]to[- ]haves?|must[- ]haves?|bonus|duties|"
    r"day[- ]to[- ]day|the (?:team|department|opportunity)|looking for)\b", re.I)
_BOILER_LINE = re.compile(
    r"equal[- ](?:employment[- ])?opportunit|regardless of (?:race|gender|age)|"
    r"reasonable accommodation|accommodations?@|protected (?:by law|veteran|characteristic)|"
    r"\bveteran status|criminal (?:histor|record|background)|background check|e-verify|"
    r"(?:salary|pay|compensation|wage) range|base (?:salary|pay)|pay transparency|"
    r"(?:yearly|annual|estimated) salary|[$€£]\s?\d{2,3}[,.]?\d{3}|\b401\s?\(?k\b|"
    r"(?:medical|dental|vision|health) (?:insurance|coverage|plan|benefits|, )|"
    r"parental leave|paid time off|\bpto\b|stock options|equity (?:grant|package|awards?|plan)|"
    r"(?:sign-on|annual|performance) bonus|privacy (?:policy|notice)|"
    r"recruit(?:ing|ment) (?:fraud|scam)|right to work|export control|"
    r"employment (?:eligibility|verification)|^#LI-", re.I)


def _is_section_heading(line: str) -> bool:
    s = line.strip()
    return bool(s) and s[:2] not in ("- ", "• ", "* ") and len(s.split()) <= 8 \
        and s[-1] not in ".,;!"


def strip_boilerplate(jd: str) -> str:
    """The posting without its employer boilerplate: sections headed "About
    Us" / "Benefits" / "Equal Opportunity" / "Interview process" (up to the next
    heading about the job: "Requirements", "What you'll do", "About the role")
    and single lines about pay, benefits or EEO law. Returns ``jd`` unchanged when fewer than ``MIN_JD_CHARS``
    would be left — a posting written in an unusual shape is better read
    whole. (No relative floor: boilerplate is two thirds of some postings.)"""
    kept, dropping = [], False
    for line in (jd or "").splitlines():
        s = line.strip().replace("\u2019", "'")
        if _is_section_heading(s):
            if _BOILER_HEADING.match(s):
                dropping = True
            elif _ROLE_HEADING.search(s):
                dropping = False         # only a heading about the job resumes it:
        if dropping or _BOILER_LINE.search(s):   # "Financial Benefits" stays dropped
            continue
        kept.append(line)
    out = _normalize("\n".join(kept))
    return out if len(out) >= MIN_JD_CHARS else (jd or "")


_FENCE = re.compile(r"^```[a-z]*\n|\n?```$", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")  # 3.5 is one number (not 3 and 5)
_SEPARATOR = re.compile(r"(?<=\d)[,\u00a0 ](?=\d{3}(?!\d))")  # 20,000 / 20 000 → 20000
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_UNCHANGED = 0.97  # line-level similarity at/above which the "rewrite" is the original


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(_SEPARATOR.sub("", text)))


_TOKEN = re.compile(r"(?<![\w+#])[A-Za-z][A-Za-z0-9]*[+#]*(?![\w+#])")


def _is_term(w: str) -> bool:
    """A technology / skill name as résumés and JDs write it: mixed case with an
    inner capital (MLOps, PyTorch, gRPC, LLMs), a digit (K8s), or a +/# suffix
    (C++, C#). Plain or all-caps words (Rust, US, IT, a "SKILLS" heading) are not."""
    if w[-1] in "+#" or any(c.isdigit() for c in w):
        return True
    return any(c.isupper() for c in w[1:]) and any(c.islower() for c in w)


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![\w+#]){re.escape(word.lower())}(?![\w+#])", text.lower()) is not None


def _stated(original: str, word: str) -> bool:
    """``word`` — or its singular / plural — is in ``original``: a résumé
    saying "LLM" or "API" states "LLMs" / "APIs" (the JD's wording), and one
    saying "PostgreSQL" states "Postgres"."""
    forms = {word} | {a for a in _SAME_NAME.get(word.lower(), ()) if len(a) > 2}
    if word.lower() == "golang":               # "go" alone is also a verb
        return _has_word(original, word) or re.search(r"(?<![\w+#])Go(?=[,;)/|]|\s*$)", original, re.M) is not None
    if word[-1] == "s" and len(word) > 2:      # VMs → VM
        forms.add(word[:-1])
    elif word[-1].isalpha():
        forms.add(word + "s")
    return any(_has_word(original, f) for f in forms)


# Upper-case words a JD uses that name no skill: places, currencies, HR terms.
_GENERIC_CAPS = frozenset(
    "US USA UK EU APAC EMEA LATAM ANZ IT HR CEO CTO CFO COO VP SVP EVP PTO OTE USD EUR "
    "GBP TWD SGD JPY HKD AUD HQ FAQ EEO EOE ADA OK CV PM AM ET PT CET UTC GMT ID TBD "
    "NA I II III IV".split())
# Words the sources contain only as part of a name or as shorthand ("Knowledge
# Assistant", "Multi-Agent", "SW testing platform"): alone, none is a skill.
_NOT_A_SKILL = frozenset("knowledge multi sw hw infra".split())
# Words too general to be a keyword on their own ("Systems", "Services") and
# the places / languages a posting names: an ATS filters on none of them, and
# telling the model "never write Services" only costs it a normal sentence.
_GENERIC_WORDS = frozenset("""systems services solutions code tools products teams workflows
    organizations partners customers processes policies groups united states america american
    europe european canada english fortune global remote hybrid""".split())
_LEAD_IN = re.compile(r"^([^:.]{3,70}):\s+\S")
_CAP_RUN = re.compile(r"[A-Z][a-z]+(?:[ -][A-Z][a-z]+)+")
_SENTENCE = re.compile(r"[.!?:;•|()]+")


_SMALL = frozenset("a an and as at by for in of on or the to with".split())


def _is_heading(tokens: list[str]) -> bool:
    """A Title Case heading ("What You'll Do", "Our Benefits"): its capitals
    are typography, not product names."""
    words = [w for w in tokens if w.lower() not in _SMALL]
    return len(words) >= 2 and all(w[0].isupper() for w in words) and \
        sum(w[1:].islower() for w in words) >= 2


def _jd_names(jd: str) -> tuple[set[str], set[str]]:
    """``(proper nouns, acronyms)`` the JD writes mid-sentence: "experience
    with Redis, Kafka and GCP" → ({Redis, Kafka}, {GCP}). A sentence's first
    word is skipped — it is capitalised for grammar, not because it names a
    product."""
    proper, acronyms = set(), set()
    for line in (jd or "").splitlines():
        line = re.sub(r"^\s*[-•*]\s*", "", line).strip()
        for sentence in _SENTENCE.split(line):
            tokens = _TOKEN.findall(sentence)
            # A list ("Rust, GCP" / "Redis, Kafka and Go") names things from its
            # first word on; a sentence's first word is just capitalised.
            items = [i for i in re.split(r",|/|\band\b|\bor\b", sentence) if i.strip()]
            is_list = len(items) >= 2 and all(len(i.split()) <= 3 for i in items)
            if not is_list and sentence.strip() == line and _is_heading(tokens):
                continue                 # "What You'll Do": a heading, not names
            for w in tokens if is_list else tokens[1:]:
                if w.isupper() and 2 <= len(w) <= 6 and w.isalpha() and w not in _GENERIC_CAPS:
                    acronyms.add(w)
                elif w[0].isupper() and w[1:].islower() and len(w) >= 2 \
                        and w.lower() not in _STOP and w != "Big":     # "Big Data" names no tool
                    proper.add(w)
    return proper, acronyms


def _body_names(jd: str) -> set[str]:
    """Proper nouns the JD writes in running text — not only in a bullet's
    Title Case lead-in ("Advanced Communication: …", "Financial Acumen: …"),
    whose capitals are typography like a heading's."""
    lines = []
    for line in (jd or "").splitlines():
        line = re.sub(r"^\s*[-•*]\s*", "", line).strip()
        m = _LEAD_IN.match(line)
        if m and _is_heading(_TOKEN.findall(m.group(1))):
            line = line[m.end(1) + 1:]
        lines.append(line)
    return _jd_names("\n".join(lines))[0]


def _only_opens_lines(jd: str, word: str) -> bool:
    """Every use of ``word`` opens a line and runs straight into the next word
    — "Improve CI/CD and observability": a verb. "Redis, Kafka and Go" opens a
    line with a name, and the comma tells them apart."""
    uses = list(re.finditer(rf"(?<![\w+#]){re.escape(word)}(?![\w+#])", jd))

    def opens(m: re.Match) -> bool:
        before = jd[jd.rfind("\n", 0, m.start()) + 1:m.start()]
        return not before.strip(" \t-•*") and re.match(r"[ \t]+[\w(]", jd[m.end():]) is not None
    return bool(uses) and all(opens(m) for m in uses)


def _expansions(text: str) -> dict[str, set[str]]:
    """Acronym → the capitalised words it abbreviates in ``text``:
    "Application Load Balancer" gives ALB, LB → those words."""
    out: dict[str, set[str]] = {}
    for run in _CAP_RUN.findall(text or ""):
        words = re.split(r"[ -]", run)
        for i in range(len(words)):
            for j in range(i + 2, len(words) + 1):
                out.setdefault("".join(w[0] for w in words[i:j]), set()).update(words[i:j])
    return out


def _injected_terms(text: str, original: str, jd: str) -> list[str]:
    """Skill / tech names the rewrite took from the job description that the
    original résumé never states — the model claiming what the job asks for.
    Every line is scanned, all-caps bullets included:

    - terms (MLOps, PyTorch, C++, K8s), any case;
    - names the JD writes mid-sentence — Redis, Elasticsearch, Go, Rust — and
      acronyms (GCP, ELT), as the rewrite writes them;
    - an acronym's expansion is the same claim: a résumé stating ML states
      "Machine Learning", one stating "Application Load Balancer" states ALB.
    Generic upper-case words (US, IT, HR …) never count."""
    if not jd:
        return []
    proper, acronyms = _jd_names(jd)
    known_acr = {a for a in acronyms | set(_expansions(text)) if _has_word(original, a)}
    expanded = set().union(*(ws for a, ws in _expansions(text).items() if a in known_acr)) \
        if known_acr else set()
    known_long = _expansions(original)
    out = set()
    for w in _TOKEN.findall(text):
        if _is_term(w):
            claimed = _has_word(jd, w)
        else:
            claimed = w in proper or w in acronyms
        if not claimed or _stated(original, w) or w in expanded:
            continue
        if w in acronyms and w in known_long:     # ML ↔ "Machine Learning" in the résumé
            continue
        out.add(w)
    return sorted(out)


# Names for the same thing: a résumé stating one states the other.
_SAME_NAME = {a: group for group in (
    frozenset({"kubernetes", "k8s"}), frozenset({"postgresql", "postgres"}),
    frozenset({"go", "golang"}), frozenset({"javascript", "js"}),
    frozenset({"typescript", "ts"}), frozenset({"mongodb", "mongo"}),
) for a in group}
_SKILL_SPLIT = re.compile(r"[,;()|/]|\band\b|&")


def _unsourced_names(text: str, known: str) -> list[str]:
    """Tool names no source states, whether or not the job asks for them:
    ``_injected_terms`` only sees what the JD names, so a model adding
    "Prometheus, Grafana" beside a real OpenSearch on its own passed (GSA,
    live 2026-12-23). Checked where a name is a claim:

    - a SKILLS item that is ONE capitalised word or tech term ("Grafana").
      Longer items ("Distributed Tracing") are often rephrasings, so only the
      tech terms in them count;
    - a bullet's tech terms (PyTorch, gRPC); its other capitals are prose.
    The label of a skill line ("Languages:") and headlines are never names."""
    long_forms, short_forms = _expansions(known), _expansions(text)

    def sourced(w: str) -> bool:
        return (any(_stated(known, n) for n in _SAME_NAME.get(w.lower(), {w}))
                or w in long_forms                           # ALB ↔ Application Load Balancer
                or any(w in words and _has_word(known, a) for a, words in short_forms.items()))

    out, in_skills = set(), False
    for u in _units(text):
        if u.isupper() and len(u.split()) <= 4:              # a section heading
            in_skills = "SKILL" in u
            continue
        bullet = u[:2] in ("- ", "• ", "* ")
        if in_skills:
            for item in _SKILL_SPLIT.split((u[2:] if bullet else u).split(":", 1)[-1]):
                words = _TOKEN.findall(item)
                single = len(words) == 1 and words[0][0].isupper() and len(words[0]) > 1 \
                    and words[0] == item.strip(" .")
                out |= {w for w in words if (single or _is_term(w)) and not sourced(w)}
        elif bullet:
            out |= {w for w in _TOKEN.findall(u) if _is_term(w) and not sourced(w)}
    return sorted(out)


# ── ATS keyword plan: what the job asks for that the candidate can claim ─────

_STOP = frozenset("""a an the and or of for to in on with by at from as into via over per
across using use used is are was were be been being this that these those it its our your
their we you they will can may must should would could have has had do does not no all any
each every more most other some such than too very also about after before during while
within without who what when where which how why join team role work working experience
strong ability years year plus nice bonus preferred required requirements responsibilities
including include etc e.g i.e us we my me he she his her them then there here if so but
not only just new great good best key help helps make makes notice benefits benefit employer
leveraging leverage proficiency proficient equipment support offer offers apply application
applications hiring candidates candidate opportunity opportunities""".split())
_PHRASE_WORD = re.compile(r"[a-z][a-z0-9+#-]*")
_PAIR = re.compile(r"(?<![\w/])[A-Za-z]{1,6}/[A-Za-z]{1,6}(?![\w/])")
# Job-title words: in every JD, never what an ATS filters on.
_TITLE_WORDS = frozenset("engineer engineers engineering senior junior staff principal lead "
                         "manager developer developers intern".split())


@dataclass(frozen=True)
class KeywordPlan:
    """The JD's keywords split by what the candidate's résumés support.
    ``supported`` — use them, in the JD's spelling (an ATS matches words);
    ``unsupported`` — what the job asks for that no source states: never claim."""
    supported: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()


def _units(text: str) -> list[str]:
    """Non-blank lines, a bullet's wrapped continuation lines joined back to it
    (PDF extraction breaks "…and reducing costs by 50%" onto its own line)."""
    out: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if out and out[-1][:2] in ("- ", "• ", "* ") and s[:2] not in ("- ", "• ", "* ") \
                and " | " not in s and not s.isupper():
            out[-1] += " " + s
        else:
            out.append(s)
    return out


def _skill_vocab(known: str) -> tuple[str, set[str]]:
    """The candidate's skill vocabulary: ``(text, names)``. ``text`` — the
    SKILLS sections' lines and the bullets, where a résumé names what the
    candidate works with (headers, titles and EDUCATION — "Master of Science" —
    are not skills). ``names`` — lower-cased single words used there AS a
    name: every word of a SKILLS line, and in bullets only tech terms,
    acronyms and capitalised names ("Kafka", "LangGraph") — "content" in
    "content-search service" is prose, not a skill."""
    skills, bullets, in_skills = [], [], False
    for u in _units(known):
        if u.isupper() and len(u.split()) <= 4:          # a section heading
            in_skills = "SKILL" in u
            continue
        if in_skills:
            skills.append(u)
        elif u[:2] in ("- ", "• ", "* "):
            bullets.append(u)
    proper, acronyms = _jd_names("\n".join(bullets))
    names = {w.lower() for w in _TOKEN.findall("\n".join(skills))}
    names |= {w.lower() for w in proper | acronyms}
    names |= {w.lower() for w in _TOKEN.findall("\n".join(bullets)) if _is_term(w)}
    return "\n".join(skills + bullets), names


def _named(names: set[str], word: str) -> bool:
    w = word.lower()
    return w in names or (w.endswith("s") and w[:-1] in names) or f"{w}s" in names


def keyword_plan(jd: str, known: str, limit: int = 25, company: str = "") -> KeywordPlan:
    """Deterministic, before any LLM call: the JD's skill terms, proper nouns,
    acronyms and two-word phrases ("distributed systems"), most frequent first,
    split by whether ``known`` (the résumé + its other variants) states them.

    Neither list carries a word that names no skill: the hiring ``company``,
    a too-general word ("Services"), and — for ``unsupported`` — a capitalised
    word the JD also writes in lower case ("Product" / "product") or only in a
    bullet's Title Case lead-in. ``accept()`` does not use these lists, so a
    shorter "never write" list loosens no fact check."""
    proper, acronyms = _jd_names(jd)
    terms = {w for w in _TOKEN.findall(jd or "") if _is_term(w)} | proper | acronyms
    # A name that opens a JD sentence ("Kubernetes, Go and MLOps") is still a
    # keyword when the candidate's résumés write it as a name mid-sentence.
    known_proper, known_acr = _jd_names(known)
    terms |= {w for w in _TOKEN.findall(jd or "") if w in known_proper or w in known_acr}
    counts = {t: len(re.findall(rf"(?<![\w+#]){re.escape(t)}(?![\w+#])", jd)) for t in terms}
    words = [w.strip("-") for w in _PHRASE_WORD.findall((jd or "").lower())]
    for a, b in zip(words, words[1:]):
        if a not in _STOP and b not in _STOP and len(a) > 2 and len(b) > 2:
            counts[f"{a} {b}"] = counts.get(f"{a} {b}", 0) + 1
    for pair in set(_PAIR.findall(jd or "")):            # CI/CD, A/B: one keyword
        counts[pair] = len(re.findall(re.escape(pair), jd))
        for part in pair.split("/"):
            counts.pop(part, None)
    own = {w.lower() for w in _TOKEN.findall(company or "")}
    own |= {f"{w}s" for w in own}                        # "Datadogs"
    for t in [t for t in counts if t.lower() in _TITLE_WORDS or t.lower() in _NOT_A_SKILL
              or t.lower() in _GENERIC_WORDS or t.lower() in own]:
        del counts[t]
    body = _body_names(jd)

    def is_name(t: str) -> bool:
        """A plain capitalised word is a name only when the JD writes it so in
        running text and never as an ordinary lower-case word."""
        if not (t[0].isupper() and t[1:].islower()):
            return True                  # MLOps, GCP, C++, CI/CD: not typography
        if len(t) >= 4 and re.search(rf"(?<![\w+#-]){t.lower()}(?![\w+#-])", jd):
            return False
        return t in body and not _only_opens_lines(jd, t)
    vocab, names = _skill_vocab(known)
    phrases = [t.lower() for t in counts if " " in t and _has_word(vocab, t)]
    supported, unsupported = [], []
    for t in sorted(counts, key=lambda t: (-counts[t], t.lower())):
        if " " in t:
            # a phrase is a keyword when the candidate's skills / bullets use it
            # too ("distributed systems"); "track record" in a summary is not one
            if t.lower() in phrases:
                supported.append(t)
        elif any(_has_word(p, t) for p in phrases):
            continue                     # "Spring" is in "spring boot", already a keyword
        elif ((_is_term(t) or "/" in t) and _stated(vocab, t)) or _named(names, t) or \
                (t in acronyms and t in _expansions(vocab)):
            supported.append(t)
        elif not _stated(known, t) and is_name(t):
            unsupported.append(t)        # stated only in a header / degree: neither
    def as_written(t: str) -> str:      # an ATS matches the JD's own spelling
        m = re.search(rf"(?<![\w+#]){re.escape(t)}(?![\w+#])", jd, re.I) if " " in t else None
        return re.sub(r"\s+", " ", m.group(0)) if m else t
    return KeywordPlan(tuple(as_written(t) for t in supported[:limit]),
                       tuple(unsupported[:limit]))


def keyword_coverage(text: str, plan: KeywordPlan) -> tuple[list[str], list[str]]:
    """``(covered, missing)`` — which supported keywords the résumé states."""
    covered = [k for k in plan.supported if _stated(text, k)]
    return covered, [k for k in plan.supported if k not in covered]


def _bullets(text: str) -> list[str]:
    return [ln.strip()[2:].strip() for ln in text.splitlines()
            if ln.strip()[:2] in ("- ", "• ", "* ")]


def metric_share(text: str) -> float:
    """Share of bullets stating a number (a measurable result or scale)."""
    bullets = _bullets(text)
    return sum(bool(_NUMBER.search(b)) for b in bullets) / len(bullets) if bullets else 0.0


_SKILL_LINE = re.compile(r"[^:.]{2,40}:\s+[^,]+(?:,[^,]+){2,}$")   # "Cloud: AWS, GCP, Azure"


def _tech_names(bullet: str) -> set[str]:
    """The tools a bullet names: terms (EKS… K8s, DynamoDB), acronyms and
    capitalised names written mid-sentence."""
    proper, acronyms = _jd_names(bullet)
    return {w.lower() for w in proper | acronyms} | \
        {w.lower() for w in _TOKEN.findall(bullet) if _is_term(w)}


def duplicate_bullets(text: str) -> list[str]:
    """Bullets that repeat an earlier one — a résumé library tells one
    achievement once per version, and a rewrite that borrows from two of them
    tells it twice:

    - ≥ 85 % similar wording;
    - the same result: the same two (or more) numbers on overlapping work
      ("…improving response quality by 40% and reducing effort by 30%", twice);
    - the same build: three or more tools in common — (nearly) every tool the
      shorter list names — plus a shared number, or four tools without one
      ("EKS clusters using AWS CDK for 20+ microservices" / "AWS CDK to
      provision Amazon EKS … hosting 20+ production microservices"). Two
      bullets that only share a language stack (Java, Scala, Hadoop) are
      different work, and a "Cloud: AWS, GCP, …" skills line repeats nothing."""
    seen: list[tuple[str, set[str], set[str], set[str]]] = []
    dupes = []
    for b in _bullets(text):
        norm = re.sub(r"\W+", " ", b.lower()).strip()
        if _SKILL_LINE.match(b):
            continue
        nums, words, names = _numbers(b), _content(b), _tech_names(b)
        for s_norm, s_nums, s_words, s_names in seen:
            same_result = len(nums & s_nums) >= 2 and words and s_words and \
                len(words & s_words) / len(words | s_words) >= 0.25
            shared = names & s_names
            same_build = len(shared) >= (3 if nums & s_nums else 4) and \
                len(shared) >= 0.75 * min(len(names), len(s_names))
            if same_result or same_build or \
                    SequenceMatcher(None, norm, s_norm).ratio() >= 0.85:
                dupes.append(b)
                break
        seen.append((norm, nums, words, names))
    return dupes


def review(text: str, original: str, plan: KeywordPlan) -> list[str]:
    """What keeps an accepted (safe) rewrite from being a good one for THIS
    job — notes for the one corrective retry, [] when nothing:
    supported ATS keywords left out, fewer bullets with a metric than the
    original, and bullets that say the same thing twice."""
    notes = []
    covered, missing = keyword_coverage(text, plan)
    if plan.supported and len(covered) < 0.8 * len(plan.supported):
        notes.append("work in these job keywords the candidate's résumés support, spelled "
                     "exactly so: " + ", ".join(missing[:12]))
    if _bullets(original) and metric_share(text) < metric_share(original) - 0.1:
        notes.append(f"only {metric_share(text):.0%} of bullets state a number (the original: "
                     f"{metric_share(original):.0%}) — keep each bullet's measurable result "
                     "from the sources")
    dupes = duplicate_bullets(text)
    if dupes:
        notes.append("merge bullets that repeat each other: " + "; ".join(d[:60] for d in dupes[:3]))
    return notes


def quality(text: str, original: str, plan: KeywordPlan) -> float:
    """One number to pick the better of two safe rewrites: keyword coverage
    plus metric share, less a penalty per duplicate bullet."""
    covered, _ = keyword_coverage(text, plan)
    cov = len(covered) / len(plan.supported) if plan.supported else 1.0
    return cov + metric_share(text) - 0.1 * len(duplicate_bullets(text))


_BIND_STOP = _STOP | frozenset("""built build developed develop designed design led lead
reduced reducing reduce improved improving improve enabled enabling enable system systems
platform platforms real-time data cut cutting increased increasing boosted""".split())


def _content(text: str) -> set[str]:
    return {w for w in _PHRASE_WORD.findall(text.lower()) if w not in _BIND_STOP and len(w) > 2}


def misattributed_metrics(text: str, known: str) -> list[str]:
    """Numbers moved onto different work: a bullet states a number the
    sources state only in bullets about something else ("serving 3M users"
    pinned on a Kafka pipeline). A number's home is any source line that
    states it; the bullet must share ≥ 25 % of its content words with one
    of them. Skill lists and short bullets are not checked.

    Calibrated on 467 real tailored résumés (Dec 2026): 0 flagged."""
    homes_by: dict[str, list[set[str]]] = {}
    for u in _units(known):
        for n in _numbers(u) - set(_YEAR.findall(u)):
            homes_by.setdefault(n, []).append(_content(u))
    bad = []
    for b in _units(text):
        if b[:2] not in ("- ", "• ", "* ") or ":" in b[:40]:
            continue
        words = _content(b)
        if len(words) < 3:
            continue
        for n in sorted(_numbers(b) - set(_YEAR.findall(b))):
            homes = homes_by.get(n)
            if homes and max(len(words & h) for h in homes) / len(words) < 0.25:
                bad.append(f"{n} ('{b[2:60].strip()}…')")
    return bad


def dropped_numbers(text: str, original: str) -> list[str]:
    """Numbers (metrics, counts) the original states that the rewrite lost —
    allowed when a whole unrelated bullet goes, so evidence for the log only."""
    return sorted(_numbers(original) - _numbers(text), key=lambda n: (len(n), n))


def _lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip()]


def _has_name(text: str, name: str) -> bool:
    """Every token of ``name`` appears in ``text`` as a whole word — "Ann Li"
    is not in "Planning reliable services". Case-insensitive. A token with
    non-ASCII letters (e.g. CJK, written without spaces) matches as a substring."""
    words = name.lower().split()
    if not words:
        return False
    t = text.lower()
    return all(
        re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) if w.isascii() else w in t
        for w in words)


def _lost_identity(text: str, original: str, identity: dict | None) -> str:
    """The candidate's e-mail / name that the original states but the rewrite
    dropped — the sign of a model that wrote someone else's résumé (or none)."""
    t, o = text.lower(), original.lower()
    email = ((identity or {}).get("email") or "").strip().lower()
    name = " ".join(((identity or {}).get(k) or "").strip() for k in ("first_name", "last_name")).strip()
    if email and email in o and email not in t:
        return email
    if name and _has_name(original, name) and not _has_name(text, name):
        return name
    return ""


def accept(tailored: str, original: str, identity: dict | None = None,
           jd: str = "", facts: str = "") -> tuple[str, str]:
    """``(text, "")`` when the LLM really produced a tailored version of THIS
    résumé that is safe to send, else ``("", why)``:

    - not empty, and not truncated (at least 40 % of the original's length);
    - actually rewritten — not the original handed back (near-)unchanged;
    - still the candidate's — keeps the e-mail / name the original states
      (``identity``: first_name / last_name / email);
    - every role kept — every year the original states is still there;
    - no invented facts — numbers are cheap to check: a year, a percentage or a
      "5+ years" the original doesn't contain (digit separators ignored);
    - no borrowed skills — a tech name (MLOps, PyTorch, C++) the job
      description (``jd``) asks for but the original never states;
    - no added skills — a tool name neither the résumé nor ``facts`` states,
      even when the job never mentions it (``_unsourced_names``).

    ``facts`` — the candidate's other résumé variants (``resume_library``):
    a number or skill they state counts as stated, so the rewrite may borrow a
    bullet from them; the structural checks still compare to ``original``."""
    text = _normalize(_FENCE.sub("", (tailored or "").strip()))
    if not text:
        return "", "empty answer"
    if len(text) < 0.4 * len(original):
        return "", f"too short ({len(text)} of {len(original)} chars)"
    if SequenceMatcher(None, _lines(original), _lines(text)).ratio() >= _UNCHANGED:
        return "", "not tailored: the résumé came back unchanged"
    lost = _lost_identity(text, original, identity)
    if lost:
        return "", f"not the candidate's résumé any more (dropped '{lost}')"
    dropped = sorted(set(_YEAR.findall(original)) - set(_YEAR.findall(text)))
    if dropped:
        return "", "dropped dates (a role?) the original states: " + ", ".join(dropped[:5])
    known = f"{original}\n{facts}" if facts else original
    invented = sorted(_numbers(text) - _numbers(known))
    if invented:
        return "", "numbers not in the original résumé: " + ", ".join(invented[:5])
    moved = misattributed_metrics(text, known)
    if moved:
        return "", "numbers attached to different work than in the sources: " + \
            ", ".join(moved[:3])
    borrowed = _injected_terms(text, known, jd)
    if borrowed:
        return "", "terms from the job description the original never states: " + \
            ", ".join(borrowed[:5])
    unsourced = _unsourced_names(text, known)
    if unsourced:
        return "", "tools or skills no résumé version states: " + ", ".join(unsourced[:5])
    return text, ""


def retry_feedback(why: str, avoid: tuple[str, ...] = ()) -> str:
    """The note for the one corrective retry after ``accept()`` rejected a
    rewrite: what the fact check found, so the model fixes exactly that. Most
    rejections are a single borrowed term — the rest of the rewrite was fine."""
    return ("IMPORTANT: your previous version was rejected by an automated fact "
            f"check: {why}. Write it again and fix exactly that — every skill, "
            "number, date, name and e-mail must appear in the base résumé or the "
            "other versions above; if the job asks for something the candidate "
            "doesn't state, leave it out."
            + (f" None of these may appear anywhere: {', '.join(avoid)}." if avoid else "")
            + (" Delete every occurrence of those numbers — a number the sources "
               "don't state (e.g. years of experience worked out from the dates) "
               "goes, it is never replaced by another estimate."
               if why.startswith("numbers not in") else ""))


def improve_feedback(notes: list[str]) -> str:
    """The note for the corrective retry after ``review()`` found a safe but
    weak rewrite."""
    return ("IMPORTANT: your previous version was accurate but not yet tailored "
            "enough. Write it again and: " + "; ".join(notes) + ". Every fact still "
            "comes only from the base résumé and the other versions.")


def tailor_with_checks(ask: Callable[[KeywordPlan, str], str], resume_text: str, jd: str,
                       supplement: str = "", identity: dict | None = None,
                       log: Callable[[str], None] = lambda _m: None,
                       title: str = "", company: str = "") -> str:
    """Rewrite → fact check → quality review, with ONE corrective retry spent
    on whichever problem the first answer has. Returns the résumé to paste, or
    "" (upload the file). ``ask(plan, feedback)`` is the LLM call: it returns
    the raw rewrite and may raise (an LLM error is not retried).

    - fact check (``accept``) fails → retry with its reason; a second failure
      gives "" — an unsafe résumé is never sent;
    - safe but weak (``review``: ATS keywords left out, metrics lost,
      duplicate bullets) → retry with those notes and keep the better of the
      two safe answers (``quality``)."""
    known = f"{resume_text}\n{supplement}" if supplement else resume_text
    plan = keyword_plan(jd, known, company=company)
    label = f"'{title[:60]}'"

    def attempt(feedback: str) -> tuple[str, str]:
        return accept(ask(plan, feedback) or "", resume_text, identity, jd, facts=supplement)

    try:
        text, why = attempt("")
        if why:
            log(f"Tailored résumé for {label} failed the fact check ({why[:120]}); retrying once.")
            text, why = attempt(retry_feedback(why, plan.unsupported))
        elif notes := review(text, resume_text, plan):
            log(f"Tailored résumé for {label} is safe but generic ({'; '.join(notes)[:160]}); "
                "retrying once.")
            better, why2 = attempt(improve_feedback(notes))
            if not why2 and quality(better, resume_text, plan) >= quality(text, resume_text, plan):
                text = better
            else:
                log(f"Kept the first version for {label} "
                    f"({'retry failed the fact check: ' + why2[:80] if why2 else 'retry was no better'}).")
    except Exception as exc:  # noqa: BLE001 — tailoring must never cost the application
        text, why = "", f"{type(exc).__name__}: {exc}"
    if why:
        log(f"Tailored résumé rejected for {label} ({why[:120]}); uploading the file instead.")
        return ""
    covered, missing = keyword_coverage(text, plan)
    log(f"Résumé tailored to {label} ({len(text)} chars, pasted) — ATS keywords "
        f"{len(covered)}/{len(plan.supported)}"
        + (f" (missing: {', '.join(missing[:5])})" if missing else "")
        + f"; bullets with a number {metric_share(resume_text):.0%} → {metric_share(text):.0%}"
        + f"; JD terms in its top section {jd_focus(resume_text, jd):.0%} → {jd_focus(text, jd):.0%}"
        + (f"; not claimed (no source states them): {', '.join(plan.unsupported[:6])}"
           if plan.unsupported else ""))
    dropped = dropped_numbers(text, resume_text)
    if dropped:
        log(f"  numbers left out (whole bullets dropped): {', '.join(dropped[:8])}")
    return text


_WORD = re.compile(r"[a-z][a-z0-9+#.-]{2,}")


def jd_focus(resume: str, jd: str) -> float:
    """Share of the job-description terms the résumé mentions that already
    appear in its top 40 % — tailoring should raise it. Evidence for the run
    log, never a gate (0.0 when they share no terms)."""
    def words(t: str) -> set[str]:
        return {w.rstrip(".") for w in _WORD.findall(t.lower())}
    shared = words(jd) & words(resume)
    if not shared:
        return 0.0
    return len(shared & words(resume[:int(len(resume) * 0.4)])) / len(shared)


@dataclass(frozen=True)
class Tailor:
    """A run's LLM steps for tailoring, built by the flow.

    ``rewrite(resume_text, job_data)`` returns the tailored résumé ("" to keep
    the file); with a résumé library it is called as ``rewrite(resume_text,
    job_data, supplement=<the other variants' text>)``. ``read_pdf(path)`` transcribes a PDF pypdf gets no text from (a
    scanned / image-only résumé); None when the run's model can't read PDFs."""
    rewrite: Callable[[str, dict], str]
    read_pdf: Callable[[str], str] | None = None


def _is_candidates(text: str, profile: dict) -> bool:
    """The transcript names the candidate (e-mail, or first + last name). A
    model that never received the PDF (some clients drop attachments silently)
    can only invent a résumé — and it won't contain these."""
    email = (profile.get("email") or "").strip().lower()
    first, last = ((profile.get(k) or "").strip() for k in ("first_name", "last_name"))
    return bool(email and email in text.lower()) or \
        bool(first and last and _has_name(text, f"{first} {last}"))


def _read_pdf_with_llm(tailor: Tailor, path: str, profile: dict,
                       log: Callable[[str], None]) -> str:
    """The résumé PDF transcribed by the run's LLM; "" on any failure or when
    the transcript isn't recognisably the candidate's."""
    log("Résumé PDF has no text layer — asking the LLM to read it (once per run)...")
    try:
        text = _normalize(off_loop(tailor.read_pdf, path) or "")
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ LLM could not read the résumé PDF ({type(exc).__name__}: {exc})")
        return ""
    if not _is_candidates(text, profile):
        log("⚠ LLM transcript of the résumé doesn't name the candidate — discarded")
        return ""
    return text


def _can_read_pdf(tailor: Tailor, path: str) -> bool:
    return tailor.read_pdf is not None and os.path.splitext(path or "")[1].lower() == ".pdf"


def _usable(text: str, resume_path: str, log: Callable[[str], None],
            warnings: list[str]) -> bool:
    """The résumé text can stand in for the file: some text, and all of it —
    a rewrite of a truncated résumé could drop a later role unnoticed."""
    name = os.path.basename(resume_path or "")
    if not text:
        msg = (f"tailor_resume: no text could be read from '{name}' "
               "(use a .pdf, .txt or .md; a scanned PDF needs a model that reads PDFs) "
               "— uploading the file as is")
    elif len(text) > MAX_RESUME_CHARS:
        msg = (f"tailor_resume: '{name}' is {len(text)} chars of text, over the "
               f"{MAX_RESUME_CHARS}-char limit — uploading the file as is")
    else:
        log(f"tailor_resume on: Greenhouse (pasted) and Workday (PDF) get a JD-tailored version "
            f"({len(text)} chars of résumé text)")
        return True
    warnings.append(msg)
    log(f"⚠ {msg}")
    return False


def bind_tailor(tailor: Tailor | None, resume_path: str, profile: dict,
                log: Callable[[str], None], warnings: list[str],
                supplement: str = "") -> Callable[[dict], str] | None:
    """``tailor.rewrite`` bound to the résumé's text, ready for
    ``profile["tailor_resume"]``; None (file upload only) when tailoring is off
    or no usable text can be had from the résumé.

    pypdf / .txt is read now. A scanned PDF is transcribed by the LLM only when
    the first job that would paste it asks — a run that pastes nothing pays
    for no transcription — and the result (or the failure) is cached for the
    rest of the run; a failed read then returns "" (keep the file).

    ``supplement``: the candidate's other résumé variants, passed to
    ``rewrite`` as extra facts (see ``resume_library``)."""
    if tailor is None:
        return None

    def call(text: str, job_data: dict) -> str:
        if supplement:
            return tailor.rewrite(text, job_data, supplement=supplement)
        return tailor.rewrite(text, job_data)
    resume_text = load_resume_text(resume_path)
    if resume_text or not _can_read_pdf(tailor, resume_path):
        if not _usable(resume_text, resume_path, log, warnings):
            return None
        return lambda job_data: call(resume_text, job_data)

    lock, cache = threading.Lock(), {}

    def rewrite(job_data: dict) -> str:
        with lock:
            if "text" not in cache:
                text = _read_pdf_with_llm(tailor, resume_path, profile, log)
                cache["text"] = text if _usable(text, resume_path, log, warnings) else ""
        return call(cache["text"], job_data) if cache["text"] else ""
    return rewrite


DEFAULT_COPY_DIR = "data/tailored_resumes"


def save_copy(text: str, job_data: dict) -> str:
    """Keep the tailored résumé on disk (``TAILORED_RESUME_DIR``, default
    data/tailored_resumes — git-ignored) so you can read exactly what was sent
    under your name; the run result doesn't carry it. Returns the path, "" on
    any failure (never raises).

    Never overwrites: a second copy for the same job (a re-run, or two runs
    racing on one job) is ``<company>_<id>_2.txt`` and so on — created
    exclusively, so one run can't replace the copy of what another sent.
    The run result's ``answers`` stay the record of what each run submitted."""
    try:
        folder = os.getenv("TAILORED_RESUME_DIR", DEFAULT_COPY_DIR)
        company = re.sub(r"[^a-z0-9]+", "-", (job_data.get("company_name") or "job").lower()).strip("-")
        job_id = re.sub(r"[^A-Za-z0-9_-]+", "-", str(job_data.get("id") or "")).strip("-")
        stem = os.path.join(folder, f"{company or 'job'}_{job_id or 'unknown'}")
        os.makedirs(folder, exist_ok=True)
        for n in range(1, 1000):
            path = f"{stem}.txt" if n == 1 else f"{stem}_{n}.txt"
            try:
                with open(path, "x", encoding="utf-8") as fh:
                    fh.write(text)
                return path
            except FileExistsError:
                continue
        return ""
    except Exception:  # noqa: BLE001 — an audit copy must never cost the application
        return ""


def tailored_text(profile: dict, job_data: dict) -> str:
    """The tailored résumé for this job, or "" to keep the file upload. Never raises."""
    tailor = profile.get("tailor_resume")
    if tailor is None:
        return ""
    try:
        return (off_loop(tailor, job_data) or "").strip()
    except Exception:  # noqa: BLE001 — tailoring must never cost the application
        return ""


# ── the tailored résumé as a file, for forms that only take an upload ────────

_PDF_CSS = """@page { size: A4; margin: 14mm 15mm }
body { font: 9.6pt/1.36 Arial, Helvetica, sans-serif; color: #1f1f1f; margin: 0 }
h1 { font-size: 16pt; margin: 0 0 2pt } p { margin: 0 0 2pt }
h2 { font-size: 10.5pt; margin: 9pt 0 3pt; border-bottom: 0.6pt solid #999; padding-bottom: 1pt }
p.role { font-weight: bold; margin-top: 6pt; break-after: avoid } h2 { break-after: avoid }
p.item { padding-left: 9pt; text-indent: -9pt }"""


def resume_html(text: str) -> str:
    """The plain-text résumé as a simple one-column page: name, section
    headings, role lines (they carry a year) and bullets. Same words, same
    order — an ATS parses the text, so nothing is moved into columns."""
    out = []
    for i, line in enumerate(_units(text)):
        s = html.escape(line, quote=False)
        if i == 0:
            out.append(f"<h1>{s}</h1>")
        elif line.isupper() and len(line.split()) <= 4:
            out.append(f"<h2>{s}</h2>")
        elif line[:2] in ("- ", "• ", "* "):
            out.append(f"<p class=item>- {html.escape(line[2:].strip(), quote=False)}</p>")
        elif "|" in line and _YEAR.search(line):
            out.append(f"<p class=role>{s}</p>")
        else:
            out.append(f"<p>{s}</p>")
    return f"<!doctype html><meta charset=utf-8><style>{_PDF_CSS}</style>{''.join(out)}"


def _same_words(a: str, b: str) -> bool:
    """The PDF reads back as the résumé: the same words, whatever the line
    breaks — what an ATS will extract."""
    def words(t: str) -> list[str]:
        return re.findall(r"\w+", _normalize(t).lower())
    return SequenceMatcher(None, words(a), words(b), autojunk=False).ratio() >= 0.97


def tailored_name(profile: dict, tag: str = "") -> str:
    """The file name a recruiter sees: ``<First>_<Last>_Resume.pdf``, or
    ``…_Resume_<tag>.pdf`` where files must be told apart (``job_resumes``)."""
    name = "_".join(re.sub(r"[^\w-]+", "-", (profile.get(k) or "").strip())
                    for k in ("first_name", "last_name")).strip("_-") or "Candidate"
    tag = re.sub(r"[^A-Za-z0-9-]+", "-", tag or "").strip("-")
    return f"{name}_Resume_{tag}.pdf" if tag else f"{name}_Resume.pdf"


def tailored_pdf(text: str, profile: dict, job_data: dict, browser_type, tag: str = "") -> str:
    """``text`` as a PDF (``tailored_name``) in its own folder beside the text copies; "" on any failure or when the PDF
    doesn't read back as the same text. Never raises.

    ``browser_type``: the running Playwright's ``chromium`` — printing needs a
    headless browser, and the one that applies is usually headed."""
    try:
        root = os.path.join(os.getenv("TAILORED_RESUME_DIR", DEFAULT_COPY_DIR), "pdf")
        slug = re.sub(r"[^\w-]+", "-", f"{job_data.get('company_name') or 'job'}_"
                                       f"{job_data.get('id') or 'unknown'}").strip("-")
        os.makedirs(root, exist_ok=True)
        folder = ""
        for n in range(1, 1000):          # never overwrite what an earlier run sent
            folder = os.path.join(root, slug if n == 1 else f"{slug}_{n}")
            try:
                os.mkdir(folder)
                break
            except FileExistsError:
                continue
        path = os.path.join(folder, tailored_name(profile, tag))
        browser = browser_type.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(resume_html(text))
            page.pdf(path=path, prefer_css_page_size=True)
        finally:
            browser.close()
        return path if _same_words(load_resume_text(path), text) else ""
    except Exception:  # noqa: BLE001 — tailoring must never cost the application
        return ""
