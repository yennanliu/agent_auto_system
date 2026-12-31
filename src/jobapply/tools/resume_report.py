"""The ``resume_tailor`` automation's building blocks: read the job descriptions,
tailor with more retries than an apply run, score, and diff.

The rewrite rules and the fact check are ``resume_tailor``'s; this module only
drives them for a report a person reads (see ``flows/resume_tailor_flow.py``).
Nothing here applies to a job. Two rules keep the report honest:

- a job description is always the page's own text: the LLM only names the first
  and last line of the posting (``slice_posting``), it never retypes it;
- the reviewer's evidence is looked up in the résumé (``parse_review``); a quote
  that isn't there is shown as unverified, not as a met requirement.
"""
import difflib
import html
import ipaddress
import json
import os
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import replace

from src.automation.flows.utils import parse_json_obj
from src.automation.tools.tw_association_tool import _reject_reason
from src.jobapply.core.geo import job_countries
from src.jobapply.tools import resume_tailor as rt
from src.jobapply.tools.resume_library import resume_files

MAX_JOBS = 10
MIN_JD_CHARS = 200
MAX_JD_TEXT = 20_000        # kept in the result for display
MAX_PAGE_LINES = 700        # numbered lines shown to the locator
_QUOTE_WORDS = 5            # a piece of a run-together quote
_CLAIMED_WORDS = 3          # summary words found in the posting and in no résumé: a duty, not a coincidence
_EXPERT_PAIRS = 2           # the same for word pairs after "expert in"
_SAME_HEADER = 0.85         # a role line at least this alike is that role, mistyped
MAX_ATTEMPTS = 3            # drafts per job: a person waits for this, not an apply loop

# ── input ────────────────────────────────────────────────────────────────────

_SEPARATOR = re.compile(r"^\s*-{3,}\s*$", re.M)
_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_LIST_PREFIX = re.compile(r"^\s*(?:\d+\s*[.,)、]|[-*•])\s*")


def parse_jobs(text: str) -> list[dict]:
    """``[{url, text}]`` from the run form. Links go one per line (list numbers
    are fine); a pasted description is a block between ``---`` lines. A block of
    links only is one job per link, anything else is one pasted posting."""
    jobs: list[dict] = []
    seen: set[str] = set()
    for block in _SEPARATOR.split(text or ""):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        bare = [_LIST_PREFIX.sub("", ln).rstrip(".,;") for ln in lines]
        if lines and all(_URL.fullmatch(b) for b in bare):
            found = [{"url": b, "text": ""} for b in bare]
        elif lines:
            m = _URL.search(block)
            found = [{"url": m.group(0).rstrip(".,;") if m else "", "text": block.strip()}]
        else:
            found = []
        for job in found:
            key = job["text"] or job["url"]
            if key not in seen:
                seen.add(key)
                jobs.append(job)
    return jobs


def expand_paths(resume_path: str) -> str:
    """``~`` expanded in a path or in each path of a comma-separated list."""
    path = os.path.expanduser((resume_path or "").strip())
    if os.path.exists(path):
        return path
    return ",".join(os.path.expanduser(p.strip()) for p in path.split(",") if p.strip())


def path_refusal(resume_path: str, trusted: bool) -> str:
    """Why this run may not read ``resume_path``, or "".

    The report shows the file's text, so a free path would let any account read
    documents off the server. Admins may name any path; everyone else only files
    under ``RESUME_TAILOR_ROOTS`` (comma-separated folders, unset = none)."""
    if trusted:
        return ""
    roots = [os.path.realpath(os.path.expanduser(r.strip()))
             for r in os.getenv("RESUME_TAILOR_ROOTS", "").split(",") if r.strip()]
    for f in resume_files(resume_path):
        real = os.path.realpath(f)
        if not any(os.path.commonpath([real, root]) == root for root in roots):
            return ("only an admin may use this résumé path; ask one to add its folder "
                    "to RESUME_TAILOR_ROOTS")
    return ""


# ── reading a posting ────────────────────────────────────────────────────────

_CLOSED = re.compile(
    r"job not found|no longer (?:available|accepting|open)|may have been taken down|"
    r"(?:job|position|posting|vacancy) (?:has been|is|was) (?:closed|filled|removed|expired)|"
    r"職缺已(?:關閉|下架)|已停止(?:招募|應徵)", re.I)


def closed_notice(text: str) -> str:
    """The page's own "this job is gone" words, or ""."""
    m = _CLOSED.search(text or "")
    return m.group(0) if m else ""


def _html_text(raw: str) -> str:
    raw = re.sub(r"<\s*(br|/p|/ul|/ol|/h\d|/div)[^>]*>", "\n", html.unescape(raw or ""), flags=re.I)
    raw = re.sub(r"<\s*li[^>]*>", "\n- ", raw, flags=re.I)
    return rt._normalize(html.unescape(re.sub(r"<[^>]+>", " ", raw)))


def json_ld_posting(blocks: list[str]) -> dict | None:
    """The schema.org ``JobPosting`` most ATS pages embed: exact and free."""
    def walk(node):
        if isinstance(node, list):
            for n in node:
                yield from walk(n)
        elif isinstance(node, dict):
            kind = node.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                yield node
            yield from walk(node.get("@graph") or [])

    for raw in blocks:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for job in walk(data):
            text = _html_text(str(job.get("description") or ""))
            if len(text) < MIN_JD_CHARS:
                continue
            org = job.get("hiringOrganization")
            return {"title": html.unescape(str(job.get("title") or "")).strip(),
                    "company": html.unescape(str(org.get("name") or "")).strip()
                    if isinstance(org, dict) else str(org or "").strip(),
                    "jd": text[:MAX_JD_TEXT]}
    return None


class PageReader:
    """Reads public job pages with one headless browser (many boards are empty
    without JavaScript). Read-only, and public addresses only: the URL comes
    from the run form, and the page's text goes back to whoever sent it."""

    def __enter__(self) -> "PageReader":
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=True)
        except BaseException:
            self._pw.stop()
            raise
        self._hosts: dict[str, str] = {}
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self._browser.close()
        finally:
            self._pw.stop()

    def _refusal(self, url: str) -> str:
        parts = urllib.parse.urlsplit(url)
        key = f"{parts.scheme}://{parts.netloc}"
        if key not in self._hosts:
            self._hosts[key] = _reject_reason(url)
        return self._hosts[key]

    def _guard(self, route) -> None:
        req = route.request
        if req.resource_type in ("image", "media", "font") or self._refusal(req.url):
            route.abort()
        else:
            route.continue_()

    def read(self, url: str) -> dict:
        """``{title, text, json_ld}``; raises ValueError with a plain reason."""
        why = self._refusal(url)
        if why:
            raise ValueError(f"link refused: {why}")
        ctx = self._browser.new_context(service_workers="block", locale="en-US")
        try:
            ctx.route("**/*", self._guard)
            page = ctx.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            # Redirect hops don't pass through route(): check where we ended up.
            addr = resp.server_addr() if resp else None
            why = self._refusal(page.url)
            if not why and addr and not ipaddress.ip_address(addr["ipAddress"].strip("[]")).is_global:
                why = "the page is served from a non-public address"
            if why:
                raise ValueError(f"link refused: {why}")
            if resp and resp.status >= 400:
                raise ValueError(f"the page answered HTTP {resp.status}")
            text, still = "", 0
            for _ in range(24):              # at most 12 s for client-side rendering
                page.wait_for_timeout(500)
                now = page.inner_text("body")
                still = still + 1 if now == text and len(now) > 400 else 0
                text = now
                if still >= 3:
                    break
            blocks = page.eval_on_selector_all(
                "script[type='application/ld+json']", "els => els.map(e => e.textContent)")
            return {"title": page.title(), "text": text, "json_ld": blocks}
        finally:
            ctx.close()


def page_lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()][:MAX_PAGE_LINES]


def numbered(lines: list[str]) -> str:
    return "\n".join(f"{n}: {ln[:400]}" for n, ln in enumerate(lines, 1))


def _squash(text: str) -> str:
    text = (text or "").lower().translate(str.maketrans("‘’“”", "''\"\""))
    return re.sub(r"\s+", " ", text).strip(" .\"'")


def slice_posting(answer: str, lines: list[str], page_title: str = "") -> dict:
    """The posting the locator pointed at: ``{title, company, jd}`` cut from the
    page's own lines. Raises ValueError when the page holds no posting."""
    obj = parse_json_obj(answer, "start_line")
    if obj is None:
        raise ValueError("could not find the job description on the page")
    found = obj.get("is_job_posting")
    if found is False or str(found).strip().lower() == "false":
        raise ValueError("no job posting on the page"
                         + (f" ({str(obj['reason'])[:160]})" if obj.get("reason") else ""))
    try:
        start, end = int(obj["start_line"]), int(obj["end_line"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("could not find the job description on the page") from None
    jd = "\n".join(lines[max(start, 1) - 1:end])
    if len(jd) < MIN_JD_CHARS:
        raise ValueError("the job description on the page is too short to tailor to")
    known = _squash(" ".join([page_title, *lines]))

    def stated(key: str) -> str:         # a name the page doesn't contain is a guess
        value = str(obj.get(key) or "").strip()
        return value if value and _squash(value) in known else ""
    return {"title": stated("title") or page_title.strip()[:160] or lines[max(start, 1) - 1][:160],
            "company": stated("company"), "jd": jd[:MAX_JD_TEXT]}


def job_data(title: str, company: str, jd: str) -> dict:
    """The Greenhouse job shape ``resume_tailor.job_description`` reads (it
    unescapes twice, so plain text goes in escaped twice)."""
    return {"title": title, "company_name": company, "content": html.escape(html.escape(jd))}


# ── tailoring and metrics ────────────────────────────────────────────────────

def identity_of(resume: str) -> dict:
    """Name and e-mail as the résumé states them, for the "still this person" check."""
    lines = [ln.strip() for ln in resume.splitlines() if ln.strip()]
    name = lines[0] if lines and len(lines[0].split()) <= 5 and not re.search(r"[\d@|:]", lines[0]) else ""
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", resume)
    first, _, last = name.rpartition(" ")
    return {"first_name": first.strip(), "last_name": last,
            "email": email.group(0).rstrip(".") if email else ""}


_COPIED_WORDS = 6      # five still catches a spelled-out name: "and model context protocol (MCP)"


def copied_from_jd(text: str, known: str, jd: str) -> list[str]:
    """Lines that repeat ``_COPIED_WORDS`` words in a row from the posting which
    no résumé version contains. ``accept`` checks numbers and tool names; this
    catches a *duty* taken from the job ("Guided engineers through ambiguous
    technical problems"). Skill lists are left out: they share words by design."""
    def runs(t: str) -> set[tuple[str, ...]]:
        w = _words(t)
        return {tuple(w[i:i + _COPIED_WORDS]) for i in range(len(w) - _COPIED_WORDS + 1)}
    foreign = runs(jd) - runs(known)
    return [u for u in rt._units(text)
            if not rt._SKILL_LINE.search(u.lstrip("-•* ")) and runs(u) & foreign]


def _summary(text: str) -> list[int]:
    """Indexes of the SUMMARY section's lines in ``text.splitlines()``."""
    out, inside = [], False
    for i, line in enumerate(text.splitlines()):
        heading = line.strip()
        if heading.isupper() and "|" not in heading and len(heading.split()) <= 4:
            inside = "SUMMARY" in heading or heading in ("PROFILE", "ABOUT")
        elif inside and heading:
            out.append(i)
    return out


def _stem(w: str) -> str:
    return re.sub(r"(ings?|ed|es|s|e)$", "", w)


def _is_bullet(unit: str) -> bool:
    return unit[:2] in ("- ", "• ", "* ")


_EXPERT = re.compile(r"\b(?:expert|expertise|specialist|proficient|skilled|adept|specializing) (?:in|at|with)\b([^.;]*)", re.I)
_SMALL_WORDS = frozenset("a an and as at by for from in into of on or that the to using with".split())


_NO_TOOL = frozenset(("api", "apis", "rest", "apache", "ai"))      # every backend job has them


def _pairs(text: str) -> set[tuple[str, str]]:
    """Neighbouring content words, never across a comma, "and" or a line end."""
    out: set[tuple[str, str]] = set()
    for piece in re.split(r"[,.;:()/|\n]|\band\b|\bor\b|&", text.lower()):
        words = [_stem(w) for w in re.findall(r"[a-z0-9+#]+", piece) if w not in _SMALL_WORDS]
        out |= set(zip(words, words[1:]))
    return out


def _front(known: str) -> str:
    """Titles, headlines, summaries and SKILLS: all but the bullets of a job."""
    return "\n".join(u for employer, u in _by_employer(known) if not (employer and _is_bullet(u)))


# "Go (side projects)" in SKILLS: stated, and by its own words not expertise.
_ASIDE = re.compile(r"([\w+#./-]+) \((?:side projects?|basic|familiar)\)", re.I)


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[a-z0-9+#]+", text.lower())}


def borrowed_skills(text: str, known: str, jd: str) -> list[str]:
    """SKILLS items no résumé version states: the names ``accept`` would refuse
    (Prometheus), and words of the posting it can't see because it knows a tool
    by its capitals ("scikit-learn")."""
    names = {*rt._unsourced_names(text, known), *rt._injected_terms(text, known, jd)}
    have, posting = _stems(known), _stems(jd)
    for short, full in rt._expansions(text).items():         # "Machine Learning" where a résumé says ML
        if rt._stated(known, short):
            have |= {_stem(w.lower()) for w in full}
    out, inside = [], False
    for unit in rt._units(text):
        if unit.isupper() and "|" not in unit and ":" not in unit:
            inside = "SKILL" in unit
        elif inside:
            for item in re.split(r"[,;()|/]", unit.split(":", 1)[-1]):
                words = [w for w in re.findall(r"[a-z0-9+#]+", item.lower()) if len(w) > 3]
                if names & set(rt._TOKEN.findall(item)) or any(_stem(w) in posting and _stem(w) not in have and not rt._stated(known, w) for w in words):
                    out.append(item.strip(" ."))
    return list(dict.fromkeys(out))


def _heading(line: str) -> bool:
    s = line.strip()
    return s.isupper() and not re.search(r"[|:,]", s) and not _is_bullet(s)


def skill_test(known: str, phrases: bool = True) -> Callable[[str], bool]:
    """Whether an item can stand in a SKILLS line: something the résumé versions
    list there, a tool or acronym they name (alone or in a phrase: "LLM agents"),
    or a phrase they use ("data pipelines"). An ordinary word is none of these:
    the posting's "Sales" and "Technical" match a résumé's "Super Sale" and
    "non-technical", and stood in SKILLS as if they were skills.

    ``phrases=False`` is for the SKILLS lines themselves: words a bullet uses
    ("performance tracking") are a keyword to write in a bullet, not a skill to list."""
    def norm(text: str) -> str:
        return " ".join(_stem(w) for w in re.findall(r"[a-z0-9+#]+", text.lower()))

    listed: set[str] = set()
    stated: list[str] = []                          # all but the labels of SKILLS lines
    inside = False
    for unit in rt._units(known):
        if _heading(unit):
            inside = "SKILL" in unit
            continue
        stated.append(unit.split(":", 1)[-1] if inside else unit)
        if inside:
            body = _ASIDE.sub(r"\1", unit.split(":", 1)[-1].lstrip("-•* "))
            for item in re.split(r"[,;()|]", body):
                listed |= {norm(x) for x in (item, *item.split("/"))}
    listed.discard("")
    employers = {w.lower() for unit in stated if unit.count("|") >= 2 and not _is_bullet(unit)
                 for w in rt._TOKEN.findall(unit.split("|")[1])}
    text_of = "\n".join(stated)
    prose = " | ".join(norm(p) for p in re.split(r"[,.;:()/|\n]", text_of))

    def named(word: str) -> bool:
        if rt._is_term(word) or (word.isupper() and len(word) > 1):
            return rt._stated(known, word)
        # "Kafka" is a name when no résumé also writes "kafka"; "Enterprise" is not.
        found = set(re.findall(rf"(?<![\w+#]){re.escape(word)}(?![\w+#])", text_of, re.I))
        return found == {word}

    def is_skill(item: str) -> bool:
        item = item.strip(" .")
        words, key = rt._TOKEN.findall(item), norm(item)
        if not key or _NO_SKILL.search(item):
            return False
        if key in listed:
            return True
        if len(words) < 2:
            return bool(words) and words[0].lower() not in employers and named(words[0])
        tools = [w for w in words if w.lower() not in _NO_TOOL and w[0].isupper() and named(w)]
        if any(rt._is_term(w) or w.isupper() for w in tools):
            return True
        if any(f" {key} " in f" {whole} " for whole in listed):         # "Cause Analysis"
            return False
        initials = "".join(w[0] for w in re.split(r"[ -]+", item))      # "Machine Learning" is ML
        return bool(tools) or (phrases and f" {key} " in f" {prose} ") or (initials.isupper() and rt._stated(known, initials))

    return is_skill


def _split_items(text: str) -> list[str]:
    """Split at the commas outside parentheses: "AWS (EKS, S3), GCP" is two items."""
    out, depth, item = [], 0, ""
    for ch in text:
        depth += (ch == "(") - (ch == ")")
        if depth == 0 and ch in ",;|":
            out.append(item.strip())
            item = ""
        else:
            item += ch
    return [i for i in (*out, item.strip()) if i]


def drop_borrowed_skills(text: str, known: str, jd: str) -> str:
    """The SKILLS lines without their ``borrowed_skills`` and what is no skill
    (``skill_test``); a line left empty goes too. A skill the résumés qualify
    gets its words back: "Go" is "Go (side projects)" wherever it is listed."""
    borrowed, is_skill = set(borrowed_skills(text, known, jd)), skill_test(known, phrases=False)
    aside = {m.group(1).lower(): m.group(0)[len(m.group(1)):] for m in _ASIDE.finditer(known)}
    if "go" in aside:
        aside["golang"] = aside["go"]

    def keep(name: str) -> bool:
        return name.strip(" .") not in borrowed and is_skill(name)

    def cleaned(item: str) -> list[str]:
        m = re.fullmatch(r"([^()]*)\((.*)\)", item)
        head, inner = (m.group(1).strip(), m.group(2)) if m else (item, "")
        if head.lower() in aside:
            return [head + aside[head.lower()]]
        if m and head and item.lower() in known.lower():       # "Infrastructure-as-Code (IaC)"
            return [item]
        parts = [p.strip() for p in head.split("/")]
        if any(p.lower() in aside for p in parts):
            return [x for p in parts for x in cleaned(p)]
        if len(parts) > 1 and any(p in borrowed for p in parts):
            head = "/".join(p for p in parts if keep(p))
        kept = [x for i in _split_items(inner) for x in cleaned(i)]
        qualified = [x for x in kept if _ASIDE.fullmatch(x)]     # no brackets inside brackets
        kept = [x for x in kept if x not in qualified]
        if not head or not (keep(head) or any(keep(p) for p in head.split("/") if "/" in head)):
            return kept + qualified
        return [f"{head} ({', '.join(kept)})" if kept else head, *qualified]

    lines, inside, out = text.splitlines(), False, []
    for line in lines:
        if _heading(line):
            inside = "SKILL" in line
        elif inside and line.strip() and line.count("(") == line.count(")"):
            lead, body = re.fullmatch(r"(\s*(?:[-•*]\s+)?(?:[^:,(]*:\s*)?)(.*)", line).groups()
            items = _split_items(body)
            left = list(dict.fromkeys(x for i in items for x in cleaned(i)))
            if items and not left:
                continue
            if left != items:
                line = lead + ", ".join(left) + ("," if body.rstrip().endswith(",") else "")
        out.append(line)
    return "\n".join(out)


def unproven_expertise(text: str, known: str, jd: str) -> str:
    """Why an "expert in …" of the summary goes too far, or "". Two signs:

    - a tool that only one job's bullets mention. Used once is not expert: it
      has to be in a SKILLS line, a headline or a summary, or in two employers' work;
    - ``_EXPERT_PAIRS`` word pairs of the posting no résumé version has ("query
      performance", "customer-facing features"): the job's list, not the candidate's."""
    lines = text.splitlines()
    claims = ", ".join(_EXPERT.findall(" ".join(lines[i] for i in _summary(text))))
    if not claims:
        return ""
    employers: dict[str, set[str]] = {}
    for employer, unit in _by_employer(known):
        if employer and _is_bullet(unit):
            for w in _TOOL.findall(unit):
                employers.setdefault(w.lower(), set()).add(employer)
    front = _front(known)
    aside = {w.lower() for w in _ASIDE.findall(front)}
    side = [w for w in dict.fromkeys(_TOOL.findall(claims)) if w[0].isupper() and w.lower() in aside]
    if side:
        return "the summary claims expertise in what the résumé calls side projects or basic: " + ", ".join(side[:4])
    proper, acronyms = rt._jd_names(f"{known}\n{jd}")
    thin = [w for w in dict.fromkeys(_TOOL.findall(claims))
            if w.lower() not in _NO_TOOL and (w in proper or w in acronyms or rt._is_term(w)) and w.lower() in employers
            and len(employers[w.lower()]) < 2 and not rt._stated(front, w)]
    if thin:
        return ("the summary claims expertise in tools only one past job mentions: " + ", ".join(thin[:4])
                + " (name them in SKILLS or a bullet instead)")
    for short, full in rt._expansions(claims).items():       # "Large Language Models" is LLM
        if len(full) > 1 and rt._stated(known, short):
            claims = re.sub(rf"(?:\b(?:{'|'.join(map(re.escape, full))})s?\b[ -]?)+", f"{short} ", claims)
    have, posting = _stems(known), _stems(jd)
    foreign = [w for w in dict.fromkeys(re.findall(r"[a-z]{4,}", claims.lower()))
               if _stem(w) in posting and _stem(w) not in have]
    if foreign:
        return f"the summary claims expertise in words of the job no résumé uses: {', '.join(foreign[:4])}"
    taken = sorted((_pairs(claims) & _pairs(jd)) - _pairs(known))
    if len(taken) >= _EXPERT_PAIRS:
        words = {_stem(w): w for w in reversed(re.findall(r"[a-z0-9+#]+", claims.lower()))}
        return ("the summary claims expertise the job asks for and no résumé states: "
                + ", ".join(" ".join(words[w] for w in pair) for pair in taken[:4]))
    return ""


def own_headline(text: str, base: str, known: str, title: str = "") -> str:
    """The line under the name, limited to what the candidate's own titles,
    headlines, summaries and SKILLS say. A role none of them states ("AI Agent
    Engineer") loses the word that made it new ("AI Engineer"), or goes back to the
    base's; a focus in the brackets none of them
    states (a team's name from the posting) is dropped. When the base's role IS the
    job ("Forward Deployed Engineer"), it stays, here and at the start of the
    summary. No model involved."""
    def headline(t: str) -> int | None:
        for i, line in enumerate(ln.strip() for ln in t.splitlines()):
            if line.isupper() and "|" not in line and "SUMMARY" in line:
                return None
            if "|" in line and "@" not in line and not _is_bullet(line):
                return i
        return None

    def split(line: str) -> tuple[str, str, str]:
        m = re.match(r"\s*([^|(]*?)\s*(?:\(([^)]*)\))?\s*(\|.*)$", line)
        return (m.group(1), m.group(2) or "", m.group(3)) if m else (line, "", "")
    at, mine = headline(text), headline(base)
    if at is None or mine is None:
        return text
    lines = text.splitlines()
    role, focus, rest = split(lines[at])
    own_role, own_focus, _ = split(base.splitlines()[mine])
    front = _front(known)
    held = " ".join(re.findall(r"[a-z]+", front.lower()))

    def is_held(words: list[str]) -> bool:
        name = " ".join(w for w in re.findall(r"[a-z]+", " ".join(words).lower()) if w not in ("senior", "former"))
        return " " in name and f" {name} " in f" {held} "
    words = role.split()
    if not is_held(words):
        shorter = [words[:i] + words[i + 1:] for i in range(1, len(words) - 1)]
        role = next((" ".join(w) for w in shorter if is_held(w)), own_role)
    if own_role and f" {_squash(own_role)} " in f" {' '.join(re.findall(r'[a-z]+', title.lower()))} ":
        opening = re.compile(r"^(?:[A-Z][\w-]* ){1,3}Engineer(?= with\b)")
        first, source = _summary(text)[:1], _summary(base)[:1]
        if first and source and base.splitlines()[source[0]].startswith(own_role):
            lines[first[0]] = opening.sub(own_role, lines[first[0]], count=1)
        role = own_role
    have = _stems(front)
    kept = [item.strip() for item in re.split(r"[/,]", focus) if item.strip()
            and all(_stem(w) in have for w in re.findall(r"[a-z0-9+#]+", item.lower())
                    if w not in _SMALL_WORDS)]
    focus = " / ".join(kept) or (own_focus if focus else "")
    lines[at] = f"{role} ({focus}) {rest}" if focus else f"{role} {rest}"
    return "\n".join(lines)


_ROLE_FILLER = frozenset(("and", "the", "former", "seasoned", "experienced", "skilled"))


def claimed_from_jd(text: str, known: str, jd: str, title: str = "") -> str:
    """Why the summary claims the job instead of the candidate, or "". Three signs,
    all about words no résumé version has: the job's own title ("Full Stack
    Developer"), a role that is in none of the candidate's titles, or ``_CLAIMED_WORDS`` words of the posting ("defining guidelines
    and leading initiatives"): a duty reworded, which ``copied_from_jd`` misses."""
    lines = text.splitlines()
    summary = " ".join(lines[i] for i in _summary(text))

    def words(t: str) -> list[str]:
        return re.findall(r"[a-z]+", t.lower())

    said, own = " ".join(words(summary)), " ".join(words(known))
    names = words(title)
    for n in range(len(names) - 2):
        run = " ".join(names[n:n + 3])
        if f" {run} " in f" {said} " and f" {run} " not in f" {own} ":
            return f"the summary claims the job's title '{run}', which no résumé states"
    # What the summary says the candidate IS, up to "with …", must be in a title,
    # headline or summary of theirs: a bullet's "full-stack workflow" is no title.
    role = re.split(r"\bwith\b|\b\w+ing\b|[,.;:]", re.sub(r"\([^)]*\)", " ", summary), maxsplit=1)[0]
    is_role = re.search(r"\b(engineer|developer|architect|lead|manager|consultant|scientist)\b", role, re.I)
    titles = {_stem(w) for u in rt._units(known) if u[:2] not in ("- ", "• ", "* ") for w in words(u)}
    unknown = [w for w in words(role) if len(w) > 2 and w not in _ROLE_FILLER and _stem(w) not in titles]
    if is_role and len(role.split()) <= 10 and unknown:
        return f"the summary calls the candidate '{role.strip()}', which no résumé states"
    posting, have = {_stem(w) for w in words(jd)}, {_stem(w) for w in words(known)}
    taken = [w for w in dict.fromkeys(words(summary))
             if len(w) > 3 and _stem(w) in posting and _stem(w) not in have]
    if len(taken) >= _CLAIMED_WORDS:
        return f"the summary states duties of the job that no résumé states: {', '.join(taken[:6])}"
    return unproven_expertise(text, known, jd)


def own_summary(text: str, base: str) -> str:
    """``text`` with the base's own summary in place of its summary."""
    lines, at, source = text.splitlines(), _summary(text), base.splitlines()
    mine = " ".join(source[i].strip() for i in _summary(base))
    if not at or not mine:
        return text
    return "\n".join(mine if i == at[0] else line for i, line in enumerate(lines) if i not in at[1:])


def _by_employer(text: str) -> list[tuple[str, str]]:
    """``[(employer, line)]``: the employer is the second field of the role line
    above ("Engineer | Acme | Taiwan | 2021 - present"), "" outside a role."""
    out, employer = [], ""
    for unit in rt._units(text):
        if "|" in unit and rt._YEAR.search(unit) and unit[:2] not in ("- ", "• ", "* "):
            employer = re.sub(r"\W+", " ", unit.split("|")[1]).strip().lower()
        elif unit.isupper():
            employer = ""
        out.append((employer, unit))
    return out


_TOOL = re.compile(r"[A-Za-z][\w+#]*")


def misplaced_tools(text: str, known: str) -> list[tuple[str, str]]:
    """``[(tool, bullet)]``: tools the candidate has, written into work no version
    says they were used for ("a gateway using JavaScript"). The bullet is compared
    with the candidate's own bullets about that work at the same employer; with
    none alike there is nothing to compare."""
    bullets = [(e, u) for e, u in _by_employer(known) if e and u[:2] in ("- ", "• ", "* ")]
    proper, acronyms = rt._jd_names("\n".join(u for _e, u in bullets))
    tools = {w.lower() for w in proper | acronyms}
    for u in rt._units(known):
        if rt._SKILL_LINE.search(u.lstrip("-•* ")):
            tools |= {w.lower() for w in _TOOL.findall(u.split(":", 1)[-1])}
    out = []
    for employer, unit in _by_employer(text):
        if not employer or unit[:2] not in ("- ", "• ", "* "):
            continue
        words = rt._content(unit)
        same = [u for e, u in bullets if e == employer
                and len(words & rt._content(u)) >= 0.4 * max(min(len(words), len(rt._content(u))), 1)]
        stated = " ".join(same).lower()
        # Substring on purpose: RxJava states Java, REST APIs state REST.
        out += [(w, unit) for w in dict.fromkeys(_TOOL.findall(unit[2:])[1:])
                if same and len(w) > 1 and w != w.lower() and w.lower() in tools and w.lower() not in stated]
    return out


_NO_SKILL = re.compile(r"\b(teams?|engineers|standards|assistants?|solutions?|issues|problems|efficiency)$|^(ai|apache|design|agents?|side projects?)$|^enterprise-grade\b|^(build|design|develop|write|ship|own)\s", re.I)


def tidy_skills(text: str) -> str:
    """A skill named twice in one SKILLS line is kept once (LLM, LLMs), and what
    is no skill at all ("engineering teams", "build workflows") goes."""
    lines, inside = text.splitlines(), False
    for i, line in enumerate(lines):
        if line.strip().isupper() and "|" not in line and ":" not in line:
            inside = "SKILL" in line
        elif inside and ":" in line and "(" not in line:
            label, items = line.split(":", 1)
            once: dict[str, str] = {}
            for item in filter(None, map(str.strip, items.split(","))):
                if not _NO_SKILL.search(item):
                    once.setdefault(re.sub(r"(?<=[a-z]{2})s$", "", item.lower()), item)
            if not once:
                continue
            lines[i] = f"{label}: " + ", ".join(once.values())
    return "\n".join(lines)


def restore_lines(draft: str, sources: str, jd: str) -> tuple[str, int]:
    """``draft`` with each bullet that fails a check swapped for the candidate's
    own bullet about the same work at the same employer, or dropped when there is
    none. Returns the text and how many lines were touched; no model involved,
    and the caller runs the full check again."""
    lines = _by_employer(draft)
    wrong = {u for _w, u in misplaced_tools(draft, sources)}
    misplaced = {i for i, (_e, u) in enumerate(lines) if u in wrong}
    own = [(e, u) for e, u in _by_employer(sources) if e and u[:2] in ("- ", "• ", "* ")]
    bad = {i for i, (_e, u) in enumerate(lines) if u[:2] in ("- ", "• ", "* ")
           and (rt.misattributed_metrics(u, sources) or copied_from_jd(u, sources, jd) or i in misplaced)}
    kept = [_words(u) for i, (_e, u) in enumerate(lines) if i not in bad]
    out = []
    for i, (employer, unit) in enumerate(lines):
        if i in bad:
            words = rt._content(unit)
            ranked = sorted(((len(words & rt._content(u)) / max(len(rt._content(u)), 1), u)
                             for e, u in own if e == employer), key=lambda p: -p[0])
            unit = next((u for share, u in ranked if share >= 0.3
                         and all(_likeness(_words(u), k) < 0.75 for k in kept)), "")
            if not unit:
                continue
            kept.append(_words(unit))
        if out and unit.isupper():
            out.append("")
        out.append(unit)
    return "\n".join(out), len(bad)


def own_contacts(text: str, base: str) -> str:
    """The lines above the first section with every contact of the base's (phone,
    e-mail, links). The writer sometimes ends the headline at the role, and the
    phone number that stood after it was gone with no check to miss it."""
    def top(t: str) -> list[str]:
        out: list[str] = []
        for line in t.splitlines():
            if out and _heading(line):
                break
            out.append(line)
        return out

    def is_contact(piece: str) -> bool:
        return "@" in piece or len(re.findall(r"\d", piece)) >= 7 or re.search(r"\w\.\w+(?:/|$)", piece) is not None

    def pieces(line: str) -> list[str]:
        return [p.strip() for p in line.split("|") if p.strip()]
    head, lines = top(text), text.splitlines()
    have = {re.sub(r"\s", "", p) for line in head for p in pieces(line)}
    for row, source in enumerate(top(base)[1:], 1):
        contacts = [p for p in pieces(source) if is_contact(p)]
        if all(re.sub(r"\s", "", c) in have for c in contacts):
            continue
        role = [p for p in pieces(source) if not is_contact(p)]
        # The draft's line of the same kind: a headline, or a line of contacts only.
        at = next((i for i, line in enumerate(head) if i and pieces(line)
                   and bool(role) == (not is_contact(pieces(line)[0]))), None)
        if at is None:
            row = min(row, next((i for i, line in enumerate(head) if not line.strip()), len(head)))
            lines.insert(row, source.strip())
            head.insert(row, source.strip())
        else:
            kept = [p for p in pieces(head[at]) if not is_contact(p)][:1] if role else []
            lines[at] = head[at] = " | ".join(kept + contacts)
    return "\n".join(lines)


def exact_headers(text: str, base: str) -> str:
    """Role, education and contact lines ("title | employer | place | dates") as
    the base writes them. They are never the model's to reword, and a slip there
    ("Self-Exployed") passes a check that looks at skills and numbers."""
    def is_header(line: str) -> bool:
        return line.count("|") >= 2 and line[:2] not in ("- ", "• ", "* ")
    def tidy(line: str) -> str:          # the template's own spacing slips stay out
        return re.sub(r"\s*\|\s*", " | ", line.strip())
    lines = text.splitlines()
    present = {_squash(tidy(line)) for line in lines}
    headers = [tidy(u) for u in rt._units(base) if is_header(u)]
    known = {_squash(h) for h in headers}
    left = [h for h in headers if _squash(h) not in present]
    for i, line in enumerate(lines):
        if not left or not is_header(line.strip()) or _squash(tidy(line)) in known:
            continue
        score, best = max((difflib.SequenceMatcher(None, _squash(u), _squash(line), autojunk=False).ratio(), u)
                          for u in left)
        if score >= _SAME_HEADER:
            lines[i] = best
            left.remove(best)
    return "\n".join(lines)


# Said with every draft. The rewriter prefers bullets with a number, and dropped
# the ones that prove what a job asks for in words (advising clients, big-name
# employers in the summary), which the reviewer then called missing.
KEEP_EVIDENCE = (
    "Before dropping anything, check it against the job's requirements. When the job asks for "
    "communication with non-technical people, work with customers or business teams, or leading "
    "work, keep the source bullet that shows it (consulting, turning business problems into "
    "solutions, \"Led ...\"), even if it has no number. If no source shows it, leave it out. Keep "
    "well-known past employers in the SUMMARY when the base summary names them.")


def tailor(ask: Callable[["rt.KeywordPlan", str], str], base: str, jd: str, facts: str,
           company: str = "", log: Callable[[str], None] = lambda _m: None, title: str = "") -> dict:
    """Up to ``MAX_ATTEMPTS`` drafts → ``{text, problem, plan, restored}``.

    ``problem`` is "" for a draft that passed the fact check. When none did, the
    failing bullets (and summary) of the last one go back to the candidate's own wording
    (``restored`` of them). If that doesn't pass either, the draft comes back with the reason, for a person to fix — never as a
    résumé that is safe to send. ``facts`` is every other variant in full: a
    truncated copy makes the check refuse bullets the candidate really wrote."""
    plan = rt.keyword_plan(jd, f"{base}\n{facts}", company=company)
    # The writer is told to work every supported word in, so it must be a skill.
    is_skill = skill_test(f"{base}\n{facts}")
    plan = replace(plan, supported=tuple(w for w in plan.supported if is_skill(w)))
    identity = identity_of(base)
    best, draft, problem, feedback = "", "", "", ""
    for n in range(1, MAX_ATTEMPTS + 1):
        try:
            raw = exact_headers(ask(plan, f"{KEEP_EVIDENCE}\n\n{feedback}".strip()) or "", base)
            raw = own_contacts(rt._FENCE.sub("", raw.strip()), base)
            raw = own_headline(tidy_skills(raw), base, f"{base}\n{facts}", title)
            raw = drop_borrowed_skills(raw, f"{base}\n{facts}", jd)
        except Exception:
            if best:
                break
            raise
        text, why = rt.accept(raw, base, identity, jd, facts=facts)
        copied = [] if why else copied_from_jd(text, f"{base}\n{facts}", jd)
        if copied:
            why = ("sentences copied from the job description that no résumé states: "
                   + "; ".join(f"'{c.lstrip('-•* ')[:90]}'" for c in copied[:3]))
        misplaced = [] if why else misplaced_tools(text, f"{base}\n{facts}")
        if misplaced:
            why = ("tools written into work no résumé says they were used for: "
                   + "; ".join(f"{w} in '{u[2:80]}'" for w, u in misplaced[:4]))
        borrowed = [] if why else borrowed_skills(text, f"{base}\n{facts}", jd)
        if borrowed:
            why = "skills from the job description no résumé states: " + ", ".join(borrowed[:5])
        why = why or claimed_from_jd(text, f"{base}\n{facts}", jd, title)
        if why:
            log(f"  draft {n} failed the fact check: {why[:160]}")
            if best:
                break                        # an improvement attempt went wrong: keep the safe one
            draft, problem = rt._normalize(rt._FENCE.sub("", raw.strip())), why
            feedback = rt.retry_feedback(why, plan.unsupported)
            continue
        improving = bool(best)
        if not best or rt.quality(text, base, plan) >= rt.quality(best, base, plan):
            best = text
        notes = rt.review(best, base, plan)
        if improving or not notes:
            break
        log(f"  draft {n} is safe but weak ({'; '.join(notes)[:160]}); trying once more")
        feedback = rt.improve_feedback(notes)
    restored = 0
    if not best and draft:
        sources = f"{base}\n{facts}"
        fixed, count = restore_lines(draft, sources, jd)
        summary = "\n".join(fixed.splitlines()[i] for i in _summary(fixed))
        if claimed_from_jd(fixed, sources, jd, title) or copied_from_jd(summary, sources, jd):
            fixed, count = own_summary(fixed, base), count + 1
        text, why = rt.accept(fixed, base, identity, jd, facts=facts) if count else ("", problem)
        if text and not copied_from_jd(text, sources, jd) and not claimed_from_jd(text, sources, jd, title) \
                and not misplaced_tools(text, sources) and not borrowed_skills(text, sources, jd):
            log(f"  {count} line(s) that failed the check were put back in your own wording")
            best, restored = text, count
    return {"text": best or draft, "problem": "" if best else problem or "empty answer",
            "plan": plan, "restored": restored}


# Capitals a posting uses for typography or its office days, never a skill.
_NOT_ASKED = frozenset("""monday tuesday wednesday thursday friday mondays tuesdays wednesdays
    thursdays fridays january february march april june july august september october november
    december computer doing bring take come along check think write responsible product public
    industry area role perks york kingdom generous""".split())


def asked_not_stated(words: tuple[str, ...] | list[str], jd: str, title: str = "") -> list[str]:
    """The plan's ``unsupported`` words as a person would list them: names the
    posting writes side by side are one item ("Six Sigma"), and words of the job
    title or "either/or" verbs ("Build/Design") are not skills."""
    in_title = {w.lower() for w in re.findall(r"[\w+#]+", title)}
    prose = tuple(re.findall(r"(?<![\w+#])[a-z]+(?![\w+#])", jd))
    left = [w for w in words if w.lower() not in in_title and w.lower() not in _NOT_ASKED
            and not job_countries(w)
            and not ("/" in w and all(len(p) > 3 and p[1:].islower() for p in w.split("/"))
                     and all(any(x.startswith(p.lower()) for x in prose) for p in w.split("/")))]
    joined = True
    while joined:
        joined = False
        for a in left:
            b = next((b for b in left if b != a and re.search(
                rf"(?<![\w+#]){re.escape(a)} {re.escape(b)}(?![\w+#])", jd)), None)
            if b:
                left = [f"{a} {b}" if w == a else w for w in left if w != b]
                joined = True
                break
    return left


def metrics(text: str, base: str, plan: "rt.KeywordPlan", jd: str = "", title: str = "") -> dict:
    """The counted part of the evaluation: no model involved."""
    covered, missing = rt.keyword_coverage(text, plan)
    return {
        "keywords_total": len(plan.supported),
        "keywords_before": len(rt.keyword_coverage(base, plan)[0]),
        "keywords_after": len(covered),
        "keywords_missing": missing,
        "not_in_resume": asked_not_stated(plan.unsupported, jd, title),
        "quantified_before": round(rt.metric_share(base), 2),
        "quantified_after": round(rt.metric_share(text), 2),
        "duplicates_before": len(rt.duplicate_bullets(base)),
        "duplicates_after": len(rt.duplicate_bullets(text)),
    }


# ── the reviewer's answer ────────────────────────────────────────────────────

_STATUSES = ("met", "partial", "missing")


def _score(value) -> int | None:
    try:
        return max(0, min(100, round(float(value))))
    except (TypeError, ValueError, OverflowError):
        return None


def _strings(value, limit: int = 8) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    return [str(v).strip()[:600] for v in items if str(v).strip()][:limit]


def _quoted(evidence: str, known: str) -> bool:
    """Is every passage of ``evidence`` in the (squashed) résumé? A reviewer may
    quote several places at once: on lines of their own, with "..." between them,
    or run together, where each piece must be ``_QUOTE_WORDS`` words in a row."""
    parts = [_squash(p.strip("-•*\"“” ")) for p in re.split(r"\n+|\.{3,}|…", evidence)]
    parts = [p for p in parts if p]
    have = " " + " ".join(re.findall(r"[^\W_]+", known)) + " "

    def pieced(part: str) -> bool:
        words, i = re.findall(r"[^\W_]+", part), 0
        while i < len(words):
            n = _QUOTE_WORDS
            if i + n > len(words) or f" {' '.join(words[i:i + n])} " not in have:
                return False
            while i + n < len(words) and f" {' '.join(words[i:i + n + 1])} " in have:
                n += 1
            i += n
        return bool(words)
    return bool(parts) and all(p in known or pieced(p) for p in parts)


def parse_review(answer: str, resume: str) -> dict | None:
    """The reviewer's JSON, checked: scores clamped, and each "met" / "partial"
    must quote the résumé. A quote that isn't there makes it ``unverified``."""
    obj = parse_json_obj(answer, "fit_score")
    if obj is None or _score(obj.get("fit_score")) is None:
        return None
    known = _squash(resume)
    requirements = []
    for r in obj.get("requirements") or []:
        if not isinstance(r, dict) or not str(r.get("requirement") or "").strip():
            continue
        status = str(r.get("status") or "").strip().lower()
        status = status if status in _STATUSES else "missing"
        evidence = str(r.get("evidence") or "").strip()[:600]
        if status == "missing":
            evidence = ""
        elif not _quoted(evidence, known):
            status = "unverified"
        requirements.append({"requirement": str(r["requirement"]).strip()[:400],
                             "status": status, "evidence": evidence})
    return {"fit_score": _score(obj["fit_score"]), "score_before": _score(obj.get("score_before")),
            "verdict": str(obj.get("verdict") or "").strip()[:800],
            "requirements": requirements[:20],
            "strengths": _strings(obj.get("strengths")), "gaps": _strings(obj.get("gaps")),
            "suggestions": _strings(obj.get("suggestions")),
            "interview_risks": _strings(obj.get("interview_risks"))}


# ── diff ─────────────────────────────────────────────────────────────────────

_WORDS = re.compile(r"\w+|\s+|[^\w\s]")
_REWORDED = 0.5       # at least this alike: the same line, reworded


def _likeness(a: list[str], b: list[str]) -> float:
    m = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return m.ratio() if m.real_quick_ratio() >= _REWORDED and m.quick_ratio() >= _REWORDED else 0.0


def _diff_units(text: str) -> list[str]:
    """``resume_tailor._units``, with a paragraph a PDF broke over several lines
    (the summary) joined again, so it is compared as one."""
    out: list[str] = []
    prose = False
    for unit in rt._units(text):
        is_prose = unit[:2] not in ("- ", "• ", "* ") and "|" not in unit and not unit.isupper()
        if is_prose and prose and len(out[-1]) > 60:
            out[-1] += " " + unit
        else:
            out.append(unit)
        prose = is_prose
    return out


def _words(line: str) -> list[str]:
    return re.findall(r"\w+", line.lower())


def word_diff(old: str, new: str) -> list[list[str]]:
    """``[[op, text]]`` with op ``=`` / ``-`` / ``+``."""
    a, b = _WORDS.findall(old), _WORDS.findall(new)
    out: list[list[str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out.append(["=", "".join(a[i1:i2])])
            continue
        if i2 > i1:
            out.append(["-", "".join(a[i1:i2])])
        if j2 > j1:
            out.append(["+", "".join(b[j1:j2])])
    return out


def diff_resume(base: str, others: list[tuple[str, str]], tailored: str) -> dict:
    """Where each tailored line comes from. A rewrite reorders bullets, so a
    plain line diff would show nearly everything as removed and added again;
    here every line is matched to its most alike source line instead.

    ``lines`` (tailored order): op ``same`` / ``changed`` (from the base) /
    ``borrowed`` (from another variant, named in ``source``) / ``new`` (no close
    source line: read it). ``removed``: base lines nothing was made from."""
    def split(text: str) -> list[tuple[str, list[str]]]:
        return [(u, _words(u)) for u in _diff_units(text)]
    base_lines = split(base)
    other_lines = [(name, u, w) for name, text in others for u, w in split(text)]
    new_lines = split(tailored)

    # The base: one-to-one, most alike pairs first.
    pairs = sorted(((_likeness(bw, nw), n, b) for n, (_, nw) in enumerate(new_lines)
                    for b, (_, bw) in enumerate(base_lines)), key=lambda p: (-p[0], p[1], p[2]))
    from_base: dict[int, tuple[float, int]] = {}
    used: set[int] = set()
    for score, n, b in pairs:
        if score < _REWORDED:
            break
        if n not in from_base and b not in used:
            from_base[n] = (score, b)
            used.add(b)

    lines = []
    for n, (text, words) in enumerate(new_lines):
        score, b = from_base.get(n, (0.0, -1))
        other = max(((_likeness(w, words), name, u) for name, u, w in other_lines),
                    key=lambda t: t[0], default=(0.0, "", ""))
        if score < 1 and other[0] >= _REWORDED and other[0] > score + 0.1:
            used.discard(b)
            lines.append({"op": "borrowed", "source": other[1], "text": text,
                          "segments": word_diff(other[2], text)})
        elif b < 0:
            lines.append({"op": "new", "text": text})
        elif base_lines[b][1] == words:      # same words; bullet marks and spacing aside
            lines.append({"op": "same", "text": text})
        else:
            lines.append({"op": "changed", "text": text, "segments": word_diff(base_lines[b][0], text)})
    return {"lines": lines,
            "removed": [u for b, (u, _) in enumerate(base_lines) if b not in used]}


def resume_pdf(text: str) -> bytes:
    """The résumé as the same one-column PDF an apply run uploads."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(rt.resume_html(text))
            return page.pdf(prefer_css_page_size=True)
        finally:
            browser.close()
