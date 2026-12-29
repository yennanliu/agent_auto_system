"""LinkedIn job search: keyword splitting, location → geoId, job-type filter codes, the
search URL and reading the result cards of one listing page.
"""
import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable

from src.jobapply.tools import linkedin_pacing as pacing
from src.jobapply.tools.ats_common import noop as _noop
from src.jobapply.tools.linkedin_session import _BASE, _JOB_VIEW, _SEARCH, _open, _stop_if_refused

# Separators between several search terms in one `keywords` string. "/" is
# deliberately NOT one: it lives inside real terms ("CI/CD", "AI/ML Engineer").
_KEYWORD_SPLIT = re.compile(r"[,，、;；|\n]+")


MAX_SEARCH_TERMS = 8


def split_keywords(keywords) -> list[str]:
    """Split ``keywords`` (a string or a list of strings) into distinct search
    terms: "Forward Deployed Engineer, AI Engineer、FDE" → three terms. Order is
    kept, blanks and case-insensitive duplicates dropped, capped at
    ``MAX_SEARCH_TERMS``."""
    parts = keywords if isinstance(keywords, (list, tuple)) else [keywords or ""]
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for term in _KEYWORD_SPLIT.split(str(part or "")):
            term = " ".join(term.split())
            if term and term.lower() not in seen:
                seen.add(term.lower())
                out.append(term)
    return out[:MAX_SEARCH_TERMS]


# ── search / listing ─────────────────────────────────────────────────────────

# The search-results page IGNORES the free-text `location=` param — it silently
# reuses the account's last-searched location — so a location must be sent as a
# numeric `geoId`. Resolved via LinkedIn's public geo typeahead; these aliases
# fix shorthand the typeahead gets wrong ("UK" → Ukraine), and the fallback
# table covers common markets when the typeahead is unreachable.
_GEO_ALIASES = {
    "uk": "United Kingdom", "gb": "United Kingdom", "england": "United Kingdom",
    "us": "United States", "usa": "United States", "u.s.": "United States",
    "america": "United States", "tw": "Taiwan", "台灣": "Taiwan", "臺灣": "Taiwan",
    "sg": "Singapore", "jp": "Japan", "日本": "Japan", "hk": "Hong Kong",
    "uae": "United Arab Emirates",
}


_GEO_FALLBACK = {
    "taiwan": "104187078", "taipei": "106907071", "singapore": "102454443", "japan": "101355337",
    "united kingdom": "101165590", "united states": "103644278",
    "hong kong": "103291313", "united arab emirates": "104305776",
}


# "Anywhere" words. LinkedIn's new search UI has NO working worldwide filter:
# with no geoId — and with the old "Worldwide" geoId 92000000, which it now
# ignores — it silently reuses the account's last-searched location (verified
# Dec 2026: a "Worldwide" search returned Malaysia jobs). So these words (and a
# blank location) resolve to no geoId and the run warns; a live run refuses
# (see run_linkedin_apply) rather than apply in whatever market was last used.
_ANYWHERE_WORDS = frozenset({"", "remote", "anywhere", "any", "worldwide",
                             "world wide", "global", "everywhere", "international"})


_IGNORED_GEO_IDS = frozenset({"92000000"})  # "Worldwide" — ignored by the new UI


_GEO_TYPEAHEAD = (_BASE + "/jobs-guest/api/typeaheadHits?typeaheadType=GEO"
                  "&geoTypes=POPULATED_PLACE,ADMIN_DIVISION_2,MARKET_AREA,COUNTRY_REGION"
                  "&query=")


def _wants_geo(location: str) -> bool:
    """True when the location names a place (not blank / 'remote' / 'anywhere'
    / 'worldwide', nor the ignored Worldwide geoId)."""
    loc = " ".join((location or "").strip().lower().split())
    return loc not in _ANYWHERE_WORDS and loc not in _IGNORED_GEO_IDS


def _anywhere_message(location: str) -> str:
    """Why a blank / worldwide location can't be searched honestly."""
    where = f"'{location.strip()}'" if (location or "").strip() else "a blank location"
    return (f"LinkedIn's job search has no working worldwide filter: with {where} "
            "it reuses the account's last-searched location, so results may come "
            "from an unrelated market. Name a country or city (e.g. 'United "
            "Kingdom', 'Singapore') or a numeric geoId.")


def _resolve_geo_id(location: str, log: Callable = None,
                    warnings: list | None = None) -> tuple[str | None, str]:
    """Map a location string to (geoId, display name). A numeric string is
    taken as a geoId as-is. Returns (None, "") when it can't be resolved — the
    caller then searches without a location filter and warns."""
    log = log or _noop
    loc = (location or "").strip()
    if not _wants_geo(loc):
        return None, ""
    if loc.isdigit():
        return loc, loc
    query = _GEO_ALIASES.get(loc.lower(), loc)
    # Built-in markets skip the network: the guest typeahead rate-limits (429)
    # and can stall up to the timeout on every run for the default "Taiwan".
    gid = _GEO_FALLBACK.get(query.lower())
    if gid:
        return gid, query
    try:
        req = urllib.request.Request(
            _GEO_TYPEAHEAD + urllib.parse.quote(query),
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 — fixed https host
            hits = json.loads(resp.read().decode("utf-8") or "[]")
        if hits and hits[0].get("id"):
            return str(hits[0]["id"]), str(hits[0].get("displayName") or query)
    except Exception as exc:  # noqa: BLE001 — fall back to the static table
        log(f"⚠ geo lookup for '{loc}' failed ({exc})")
    msg = (f"could not resolve location '{loc}' to a LinkedIn geoId; searching "
           "without a location filter (LinkedIn may reuse your last location)")
    if warnings is not None:
        warnings.append(msg)
    log(f"⚠ {msg}")
    return None, ""


# LinkedIn's f_JT job-type codes, keyed by the canonical types of
# ats_common.EMPLOYMENT_TYPES (LinkedIn has no separate "freelance" type, so
# it maps to Contract; "other" has no LinkedIn equivalent).
_JOB_TYPE_CODES = {"full_time": "F", "part_time": "P", "contract": "C",
                   "freelance": "C", "temporary": "T", "internship": "I"}


def job_type_codes(job_types: str | list[str]) -> tuple[str, list[str]]:
    """(f_JT value, entries not understood) from e.g. "part-time, contract"."""
    from src.jobapply.tools.ats_common import parse_employment_types
    text = ", ".join(job_types) if isinstance(job_types, list) else (job_types or "")
    types, unknown = parse_employment_types(text)
    codes: list[str] = []
    for t in types:
        code = _JOB_TYPE_CODES.get(t)
        if code is None:
            unknown.append(t)
        elif code not in codes:
            codes.append(code)
    return ",".join(codes), unknown


def _search_url(keywords: str, location: str, page_num: int,
                remote: bool = False, geo_id: str | None = None,
                job_types: str = "", easy_apply_only: bool = True) -> str:
    from urllib.parse import urlencode
    # f_AL=true is LinkedIn's Easy Apply filter (dropped when external-apply jobs
    # are wanted too — see include_external); results paginate by 25.
    params = {"keywords": keywords, "start": (page_num - 1) * 25}
    if easy_apply_only:
        params["f_AL"] = "true"
    if geo_id:
        params["geoId"] = geo_id
    if location:
        params["location"] = location  # ignored by the new UI; harmless, kept for logs
    if remote:
        # f_WT workplace-type filter: 1=On-site, 2=Remote, 3=Hybrid.
        params["f_WT"] = "2"
    if job_types:
        # f_JT job-type filter: comma-joined codes, e.g. "P,C" (see job_type_codes).
        # The new search UI drops it on load (verified Dec 2026), so the real
        # filter is the per-posting check (job_type_skip_reason); kept because
        # some A/B buckets may still honour it.
        params["f_JT"] = job_types
    return f"{_SEARCH}?{urlencode(params)}"


# Job cards: the new search UI marks each card with componentkey=
# "job-card-component-ref-<jobId>" (all classes obfuscated); the legacy layout
# used data-job-id. Both are read so an A/B bucket on either layout works.
_CARD_SELECTOR = "[componentkey^='job-card-component-ref-'], [data-job-id]"


_VERIFIED_SUFFIX = re.compile(r"\s*\((?:Verified job|已驗證職缺)\)\s*$")


# Reads every job card on the page (new componentkey layout + legacy
# data-job-id layout) into {job_id, title, company, applied} rows.
_READ_CARDS_JS = """() => {
    const out = [];
    const seen = new Set();
    const PREFIX = 'job-card-component-ref-';
    const cards = Array.from(document.querySelectorAll(
        "[componentkey^='" + PREFIX + "'], [data-job-id]"));
    for (const card of cards) {
        const ck = card.getAttribute('componentkey') || '';
        const id = (ck.startsWith(PREFIX) ? ck.slice(PREFIX.length)
                    : (card.getAttribute('data-job-id') || '')).trim();
        if (!id || id === '0' || seen.has(id)) continue;
        let title = '', company = '';
        if (ck.startsWith(PREFIX)) {
            // New UI: <p><span>Title (Verified job)</span><span aria-hidden>…</span></p>
            // then <p>Company</p> then <p>Location</p>.
            const ps = Array.from(card.querySelectorAll('p'));
            if (ps[0]) {
                const sr = ps[0].querySelector('span:not([aria-hidden])');
                title = sr ? sr.innerText : ps[0].innerText;
            }
            if (ps[1]) company = ps[1].innerText || '';
        } else {
            const t = card.querySelector(
                ".job-card-list__title, .job-card-list__title--link, "
                + "a.job-card-container__link, [class*='job-card'][class*='title']");
            title = t ? (t.getAttribute('aria-label') || t.innerText || '') : '';
            const c = card.querySelector(
                ".artdeco-entity-lockup__subtitle, "
                + ".job-card-container__primary-description, [class*='subtitle']");
            company = c ? (c.innerText || '') : '';
        }
        const cardText = card.innerText || '';
        seen.add(id);
        out.push({
            job_id: id,
            title: title.trim().slice(0, 200),
            company: company.trim().slice(0, 120),
            applied: /\\bApplied\\b/.test(cardText) || /已應徵/.test(cardText),
        });
    }
    return out;
}"""


def _clean_title(title: str) -> str:
    """Strip the screen-reader '(Verified job)' suffix the new cards append."""
    return _VERIFIED_SUFFIX.sub("", (title or "").strip())


def _collect_page_jobs(page, keywords: str, location: str, page_num: int,
                       log: Callable, warnings: list,
                       remote: bool = False,
                       geo_id: str | None = None,
                       job_types: str = "",
                       easy_apply_only: bool = True,
                       navigate: bool = True) -> list[dict] | None:
    """Job cards on a single listing page. Scrolls the results list to trigger
    LinkedIn's lazy load, then reads each card's job id / title / company /
    already-applied flag.

    Returns [{job_id, url, title, company, applied}], deduped by job id — or None
    if the page could not be read (transient load/parse failure). None is
    distinct from []: [] means the page loaded but had no jobs (end of results),
    so the caller stops; None means "try the next page" — a transient blip must
    not look like the end of the listing and abort the whole run.

    ``navigate=False`` reads the page already open (the run's login check loads
    page 1), so it is not requested twice."""
    url = _search_url(keywords, location, page_num, remote, geo_id, job_types,
                      easy_apply_only)
    for attempt in range(3 if navigate else 0):
        try:
            _open(page, url, log)
            page.wait_for_timeout(2000)
            break
        except pacing.LinkedInStop:
            raise
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                warnings.append(f"page {page_num}: failed to load after 3 tries ({exc})")
                log(f"⚠ Page {page_num}: failed to load after 3 attempts ({exc})")
                return None
            log(f"⚠ Page {page_num}: load attempt {attempt + 1} failed, retrying ({exc})")
            page.wait_for_timeout(2000)

    _stop_if_refused(page)

    # Scroll the results list so all ~25 cards render.
    prev = -1
    for _ in range(8):
        try:
            count = page.locator(_CARD_SELECTOR).count()
        except Exception:  # noqa: BLE001
            count = 0
        if count == prev:
            break
        prev = count
        try:
            page.evaluate(
                "() => { const l = document.querySelector('.jobs-search-results-list, "
                ".scaffold-layout__list'); if (l) l.scrollBy(0, 1500); "
                "else window.scrollBy(0, 1500); }"
            )
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(900)

    try:
        rows = page.evaluate(_READ_CARDS_JS)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"page {page_num}: could not read job cards ({exc})")
        log(f"⚠ Page {page_num}: could not read job cards ({exc})")
        return None

    # The new UI virtualises off-screen cards: the componentkey shell is in the
    # DOM but its title/company only render once scrolled into view (and may
    # unrender when scrolled away). Scroll each blank card in, re-read, and merge
    # by job id — without this, cards below the fold came back title-less and
    # the relevance gate judged a bare job id.
    rows = rows or []
    for r in rows:
        if r.get("title"):
            continue
        try:
            page.locator(
                f"[componentkey='job-card-component-ref-{r['job_id']}']"
            ).first.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(400)
            fresh = {x["job_id"]: x for x in (page.evaluate(_READ_CARDS_JS) or [])}
        except Exception:  # noqa: BLE001 — keep the id-only row
            continue
        for row in rows:
            f = fresh.get(row["job_id"])
            if f and f.get("title") and not row.get("title"):
                row.update(title=f["title"], company=f.get("company", ""),
                           applied=row.get("applied") or f.get("applied"))

    jobs = []
    for r in rows or []:
        jid = r.get("job_id", "")
        jobs.append({
            "job_id": jid,
            "url": f"{_JOB_VIEW}{jid}/",
            "title": _clean_title(r.get("title", "")) or jid,
            "company": r.get("company", ""),
            "applied": bool(r.get("applied")),
        })
    log(f"Page {page_num}: found {len(jobs)} job(s)")
    return jobs
