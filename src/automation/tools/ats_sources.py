"""
Discovery sources for ``ats_apply`` (Phase 2 of the job-platform plan).

A source finds jobs somewhere other than an employer's ATS board and returns
them in two buckets:

  * ``refs``   — links that ``ats_router.detect_ats`` resolves to a supported
    ATS (a whole board or one job). These flow into the normal adapter funnel,
    still subject to the run's keyword / location filters.
  * ``manual`` — everything else (a careers page, an e-mail address, a job-board
    page whose employer link is hidden): listed for the user to apply by hand,
    always with a link back to where it was found.

A new source is one function ``(client, keywords, locations, log) -> dict``
registered in ``SOURCES``.

What each source can actually give (verified live, Nov 2026):

  * ``hn`` — the latest "Ask HN: Who is hiring?" thread via the official
    Algolia API. ~15 % of posts link a supported ATS directly (Ashby, Lever,
    Greenhouse, Workable…); ~30 % give an e-mail. The richest source.
  * ``remoteok`` / ``remotive`` / ``weworkremotely`` — the boards' public JSON
    API / RSS. Their apply buttons do NOT expose the employer's link (RemoteOK
    redirects back to itself, Remotive needs its own flow, We Work Remotely
    requires an account behind a Cloudflare check), so only the rare listing
    whose text contains an ATS link is routed; the rest are manual, linked back
    to the board as its API terms require.

  * ``himalayas`` / ``jobicy`` / ``arbeitnow`` — free public JSON APIs with
    no key (checked live, Dec 2026). Each labels the job type ("Contractor",
    "part-time", "parttime fixed term"…) and Himalayas / Jobicy say where a
    remote hire may live; both are kept on the lead (``job_types``,
    ``remote_scope``). None of them exposes the employer's link (Himalayas'
    job pages also refuse scripts), so most listings are manual leads, linked
    back to the board as their API terms ask. Arbeitnow is mostly onsite jobs
    in Germany: its onsite listings get their real location (or "Germany"),
    never the shared matcher's "remote" default.

  * ``workingnomads`` — a JSON feed of the ~40 newest jobs (no search). Its
    ``/job/go/<id>`` link 302-redirects to the employer; the redirect is read
    (not followed) for up to 20 matching listings, so an ATS target is routed
    and any other employer page becomes the lead's ``url``. Live, most targets
    were staffing agencies (lemon.io, Proxify), not ATS boards.

  * ``seek_au`` / ``seek_nz`` / ``jobstreet_sg|my|ph|id`` — Seek's platform
    search API (one per market). Applying is Seek's own logged-in Quick Apply
    and job pages sit behind a challenge, so here every match is a manual lead;
    the ``seek_apply`` job type (``seek_apply_tool.py``) applies to them.

Not implemented (see doc/ats_apply.md): Built In (apply link only for signed-in
users), Google Jobs (needs a paid SerpAPI key), JobsDB HK / TH (HTTP 403).
"""
import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable

from src.automation.tools.ats_common import (
    NO_FILTER,
    ListingFilter,
    match_title,
    noop,
    normalize_job_types,
)
from src.automation.tools.ats_router import BoardRef, detect_ats

_HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
_HN_ITEM = "https://hn.algolia.com/api/v1/items/{id}"
_REMOTEOK = "https://remoteok.com/api"
_REMOTIVE = "https://remotive.com/api/remote-jobs"
_HIMALAYAS = "https://himalayas.app/jobs/api/search"
_JOBICY = "https://jobicy.com/api/jobs"
_ARBEITNOW = "https://www.arbeitnow.com/api/job-board-api"
_WORKING_NOMADS = "https://www.workingnomads.com/api/exposed_jobs/"
_WWR_FEEDS = ("https://weworkremotely.com/categories/remote-programming-jobs.rss",
              "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
              "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
              "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss",
              "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss")

_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+")
# Plain and lightly obfuscated addresses: jobs@acme.com, jobs [at] acme [dot] com.
# A plain "." must touch both labels: "jobs@acme.com.<p>Apply" is not
# "acme.com.apply". Spaces are only allowed around a spelled-out [dot] / dot.
_EMAIL_RE = re.compile(
    r"([a-z0-9][\w.+-]*)\s*(?:@|\[at\]|\(at\)|\sat\s)\s*"
    r"([a-z0-9-]+(?:(?:\.|\s*\[dot\]\s*|\s*\(dot\)\s*|\sdot\s)[a-z0-9-]+)+)", re.I)
_CLOSED_RE = re.compile(r"no longer (hiring|taking applications|accepting applications)|"
                        r"position(s)? (has |have been )?filled|role (is )?filled|"
                        r"\bclosed\b.{0,20}\b(role|position|hiring)", re.I)
_CAREER_HINT = re.compile(r"career|jobs?\b|apply|hiring|join|work-with-us|positions|openings|"
                          r"recruit", re.I)


def _text(html_text: str) -> str:
    """HTML → plain text, keeping paragraph breaks."""
    t = re.sub(r"<p>|<br\s*/?>", "\n", html_text or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", t))


# Links that are boilerplate, not where to apply: an employer's EEO / AAP
# policy, privacy notice, benefits page… often a posting on the same ATS
# ("Penumbra's AAP Policy Statement" → a different Lever job).
_BOILERPLATE = re.compile(r"polic(y|ies)|statement|privacy|equal (employment )?opportunit|\beeo\b|\baap\b|"
                          r"affirmative action|accommodation|benefits|notice|terms|cookie|disclaimer", re.I)
_ANCHOR_RE = re.compile(r"<a\b[^>]*?href\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</a>", re.I | re.S)


# On a job-board listing, a link only counts as *this* listing's application
# when its anchor or the words before it say so — not "take a look at our
# Senior DevOps position" (a different role) or a policy footer.
_APPLY_SIGNAL = re.compile(r"\bapply|\bapplication|submit (your )?(cv|resume|r[ée]sum[ée])", re.I)


def _links(html_text: str, need: re.Pattern | None = None) -> list[str]:
    """Every distinct URL in an HTML fragment (anchors in either quote style,
    and bare URLs), minus boilerplate links — judged by the anchor text and
    the words just before the link. With ``need``, only links whose context
    matches it are kept."""
    raw_html = html_text or ""
    found: list[tuple[str, str]] = []  # (url, anchor text + preceding words)
    for m in _ANCHOR_RE.finditer(raw_html):
        before = _text(raw_html[max(0, m.start() - 120):m.start()])[-80:]
        found.append((m.group(2), f"{before} {_text(m.group(3))}"))
    plain = _text(_ANCHOR_RE.sub(" ", raw_html))
    for m in _URL_RE.finditer(plain):
        found.append((m.group(0), plain[max(0, m.start() - 80):m.start()]))
    out: list[str] = []
    for url, context in found:
        u = html.unescape(url).rstrip(".,;:!?")
        if _BOILERPLATE.search(context) or u in out or (need is not None and not need.search(context)):
            continue
        out.append(u)
    return out


def _emails(text: str) -> list[str]:
    out: list[str] = []
    for user, domain in _EMAIL_RE.findall(text or ""):
        domain = re.sub(r"\s*(?:\[dot\]|\(dot\)|\sdot\s)\s*", ".", domain, flags=re.I)
        # "hr@acme.io.Apply now": a Title-case word after a lower-case domain is
        # the next sentence. An all-caps (ACME.CO.UK) or consistently
        # capitalised domain is kept whole.
        labels = domain.split(".")
        while (len(labels) > 2 and labels[-1][:1].isupper() and labels[-1][1:].islower()
               and labels[-2].islower()):
            labels.pop()
        domain = ".".join(labels)
        domain = re.sub(r"\s+", "", domain).strip(".").lower()
        if "." not in domain or domain.endswith((".png", ".jpg", ".gif")):
            continue
        addr = f"{user.lower()}@{domain}"
        if addr not in out:
            out.append(addr)
    return out


def _route(links: list[str]) -> tuple[list[BoardRef], list[str]]:
    """Split links into supported-ATS refs and the rest. When a company's
    specific job links are present, its bare board link is dropped: the post
    named those roles, not every opening at the company."""
    refs: list[BoardRef] = []
    other: list[str] = []
    for u in links:
        ref = detect_ats(u)
        if ref is not None and ref.supported:
            if ref not in refs:
                refs.append(ref)
        else:  # another site, or an ATS we can't apply on (Workday): a manual link
            other.append(u)
    with_jobs = {(r.platform, r.company.lower()) for r in refs if r.job_id}
    refs = [r for r in refs if r.job_id or (r.platform, r.company.lower()) not in with_jobs]
    return refs, other


def _careers_link(links: list[str]) -> str:
    """The link most likely to be where you apply: a careers / jobs page first."""
    links = [u for u in links if "ycombinator.com" not in u]
    return next((u for u in links if _CAREER_HINT.search(u)), links[0] if links else "")


# ── Hacker News: "Ask HN: Who is hiring?" ────────────────────────────────────

def latest_hn_thread(client) -> tuple[str, str]:
    """(item id, title) of the newest monthly "Who is hiring?" story."""
    resp = client.get(_HN_SEARCH, params={"tags": "story,author_whoishiring",
                                          "query": "who is hiring", "hitsPerPage": 5})
    resp.raise_for_status()
    for hit in resp.json().get("hits") or []:
        title = hit.get("title") or ""
        if title.lower().startswith("ask hn: who is hiring"):
            return str(hit["objectID"]), title
    raise RuntimeError("no 'Ask HN: Who is hiring?' thread found")


def parse_hn_post(post: dict) -> dict:
    """One top-level HN comment → ``{id, company, header, text, links, emails}``.
    The convention is a first line of ``Company | Role | Location | …``."""
    raw = post.get("text") or ""
    text = _text(raw).strip()
    header = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
    company = header.split("|")[0].strip()[:120] if "|" in header else ""
    return {"id": str(post.get("id") or ""), "company": company, "header": header[:240],
            "text": text, "links": _links(raw), "emails": _emails(text)}


_REMOTE_TEXT = re.compile(r"\bremote\b|work from home|\bwfh\b|telecommut", re.I)
_ONSITE_TEXT = re.compile(r"\bon-?site\b|\bin[- ]office\b|\bhybrid\b", re.I)


def _onsite_text(text: str) -> bool:
    """A free-text post that says onsite / hybrid and never remote."""
    return bool(_ONSITE_TEXT.search(text or "")) and not _REMOTE_TEXT.search(text or "")


def hn_source(client, keywords: list[str], locations: list[str], log: Callable = noop,
              filters: ListingFilter = NO_FILTER) -> dict:
    thread_id, title = latest_hn_thread(client)
    resp = client.get(_HN_ITEM.format(id=thread_id))
    resp.raise_for_status()
    posts = [p for p in resp.json().get("children") or [] if p.get("text")]
    refs: list[BoardRef] = []
    manual: list[dict] = []
    matched = 0
    dropped = {"type": 0, "scope": 0}
    for p in map(parse_hn_post, posts):
        # A post usually lists several roles: match keywords against the whole
        # post and locations against it too (the header is often abbreviated).
        if not match_title(p["text"], p["text"], keywords, locations):
            continue
        if _CLOSED_RE.search(p["header"]) or _CLOSED_RE.search(p["text"][:300]):
            continue  # "UPDATE: no longer hiring"
        # The header's pipe-separated parts often name the type: "| Contract |".
        types = normalize_job_types(p["header"].split("|"), p["header"])
        why = filters.reject(types, [], onsite=_onsite_text(p["header"]))
        if why:
            dropped[why] += 1
            continue
        matched += 1
        ats_refs, other = _route(p["links"])
        refs.extend(r for r in ats_refs if r not in refs)
        if ats_refs:
            continue  # the ATS adapters take it from here
        career = _careers_link(other)
        if not (career or p["emails"]):
            continue
        manual.append({
            "source": "hn", "company": p["company"] or p["header"][:60], "title": p["header"],
            "url": career, "email": ", ".join(p["emails"][:2]),
            "source_url": f"https://news.ycombinator.com/item?id={p['id']}",
            "reason": "posted on HN Who is hiring without a supported ATS link — "
                      + ("e-mail or " if p["emails"] else "") + "apply via the link",
            "employment_types": types,
        })
    log(f"hn: '{title}' — {len(posts)} posts, {matched} matching, "
        f"{len(refs)} ATS link(s), {len(manual)} manual lead(s)"
        + (f", {dropped['type']} other job type(s), {dropped['scope']} outside the remote scope"
           if filters.active else ""))
    return {"refs": refs, "manual": manual, "warnings": [], "filtered": dropped}


# ── remote job boards (discovery only; employer links are hidden) ────────────

# Optional listing keys a board may fill, copied onto its manual leads:
#   job_types     the board's own job-type labels, verbatim ("Contractor", "part-time")
#   remote_scope  where a remote hire may live, as the board lists it ([] = not stated)
#   company_slug  the board's id for the employer (used to find its ATS board)
# and, not copied: ``onsite`` (True = the board says this is not a remote job;
# a remote_scope filter drops it).
_LISTING_EXTRAS = ("job_types", "remote_scope", "company_slug")


def _board_jobs(name: str, label: str, jobs: list[dict], keywords, locations, log,
                reason: str = "", filters: ListingFilter = NO_FILTER) -> dict:
    """Shared tail for the remote boards: filter (keywords, location, job type,
    remote scope), route any ATS link found in the listing text, list the rest
    for manual apply with a link back."""
    refs: list[BoardRef] = []
    manual: list[dict] = []
    dropped = {"type": 0, "scope": 0}
    for j in jobs:
        if not match_title(j["title"], j["location"] or "remote", keywords, locations):
            continue
        types = normalize_job_types(j.get("job_types"), j["title"])
        why = filters.reject(types, j.get("remote_scope") or [], onsite=bool(j.get("onsite")))
        if why:
            dropped[why] += 1
            continue
        # Only a link presented as how to apply for THIS listing is routed;
        # cross-promoted roles and footers leave the listing as a manual lead.
        ats_refs, _ = _route(_links(j.get("html", ""), need=_APPLY_SIGNAL)
                             + ([j["apply_url"]] if j.get("apply_url") else []))
        job_refs = [r for r in ats_refs if r.job_id] or ats_refs
        if job_refs:
            refs.extend(r for r in job_refs if r not in refs)
            continue
        manual.append({
            "source": name, "company": j["company"], "title": j["title"],
            "location": j["location"], "url": j.get("employer_url") or j["url"], "email": "",
            "source_url": j["url"],
            "reason": j.get("reason") or reason or (f"via {label} — the board doesn't expose the "
                                                    "employer's application link; open url to apply"),
            # What the board says about the job, when it says it: its own
            # job-type labels and where a remote hire may live.
            **{k: j[k] for k in _LISTING_EXTRAS if j.get(k)},
            "employment_types": types,      # canonical; [] = the board doesn't say
        })
    log(f"{name}: {len(jobs)} listing(s), {len(refs)} routed to an ATS, {len(manual)} manual"
        + (f", {dropped['type']} other job type(s), {dropped['scope']} outside the remote scope"
           if filters.active else ""))
    return {"refs": refs, "manual": manual, "warnings": [], "filtered": dropped}


def remoteok_source(client, keywords, locations, log: Callable = noop,
                    filters: ListingFilter = NO_FILTER) -> dict:
    resp = client.get(_REMOTEOK)
    resp.raise_for_status()
    data = resp.json()
    jobs = [{"title": (j.get("position") or "").strip(), "company": (j.get("company") or "").strip(),
             "location": (j.get("location") or "").strip(), "url": j.get("url") or "",
             "apply_url": j.get("apply_url") or "", "html": j.get("description") or "",
             "remote_scope": _scope_list(j.get("location"))}
            for j in (data[1:] if isinstance(data, list) else []) if isinstance(j, dict) and j.get("id")]
    return _board_jobs("remoteok", "Remote OK", jobs, keywords, locations, log, filters=filters)


_REMOTIVE_MAX_SEARCHES = 5  # be gentle with a free API


def remotive_source(client, keywords, locations, log: Callable = noop,
                    filters: ListingFilter = NO_FILTER) -> dict:
    # The API takes one search term, so search each keyword and merge — a
    # single "python" search would drop the "designer" alternative before the
    # shared matcher ever sees it. No keywords: the software-dev category.
    queries = [{"search": k} for k in keywords[:_REMOTIVE_MAX_SEARCHES]] or [{"category": "software-dev"}]
    warnings = [f"remotive: searched only the first {_REMOTIVE_MAX_SEARCHES} keywords"] \
        if len(keywords) > _REMOTIVE_MAX_SEARCHES else []
    jobs: list[dict] = []
    seen: set[str] = set()
    for params in queries:
        resp = client.get(_REMOTIVE, params=params)
        resp.raise_for_status()
        for j in resp.json().get("jobs") or []:
            url = j.get("url") or ""
            if url in seen:
                continue
            seen.add(url)
            jobs.append({"title": (j.get("title") or "").strip(),
                         "company": (j.get("company_name") or "").strip(),
                         "location": (j.get("candidate_required_location") or "").strip(),
                         "url": url, "html": j.get("description") or "",
                         "job_types": [j["job_type"]] if j.get("job_type") else [],
                         "remote_scope": _scope_list(j.get("candidate_required_location"))})
    out = _board_jobs("remotive", "Remotive", jobs, keywords, locations, log, filters=filters)
    out["warnings"] = warnings
    return out


def parse_wwr_feed(xml_text: str) -> list[dict]:
    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        title = (item.findtext("title") or "").strip()
        company, _, role = title.partition(":")
        jobs.append({"title": (role or company).strip(), "company": company.strip() if role else "",
                     "location": (item.findtext("region") or "").strip(),
                     "url": (item.findtext("link") or "").strip(),
                     "html": item.findtext("description") or "",
                     "remote_scope": _scope_list(item.findtext("region"))})
    return jobs


def weworkremotely_source(client, keywords, locations, log: Callable = noop,
                          filters: ListingFilter = NO_FILTER) -> dict:
    jobs: list[dict] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for feed in _WWR_FEEDS:
        try:
            resp = client.get(feed)
            resp.raise_for_status()
            for j in parse_wwr_feed(resp.text):
                if j["url"] not in seen:
                    seen.add(j["url"])
                    jobs.append(j)
        except Exception as exc:  # noqa: BLE001 — one feed down never sinks the rest
            warnings.append(f"weworkremotely: {feed.rsplit('/', 1)[-1]} unavailable ({exc})")
    out = _board_jobs("weworkremotely", "We Work Remotely", jobs, keywords, locations, log, filters=filters)
    out["warnings"] = warnings
    return out


# ── Himalayas / Jobicy / Arbeitnow (free public JSON APIs, no key) ───────────

_BOARD_MAX_SEARCHES = 5     # one search per keyword alternative, like Remotive
_HIMALAYAS_MAX_PAGES = 2    # 20 jobs a page
_JOBICY_COUNT = 50
_ARBEITNOW_MAX_PAGES = 2    # 300 jobs a page; the API has no search parameter


_NO_SCOPE = re.compile(r"(?:fully |100% ?)?remote(?: only| job)?", re.I)


def _scope_list(text) -> list[str]:
    """A board's free-text hire location ("USA, Canada, USA timezones") as a list.
    A bare "Remote" says nothing about where the hire may live, so it is dropped
    (an empty scope = not stated, which every scope filter lets through)."""
    return [p.strip() for p in re.split(r"[,;]", text or "")
            if p.strip() and not _NO_SCOPE.fullmatch(p.strip())]


# Canonical job type → the board's own filter value (checked live, Dec 2026).
# Himalayas has no "freelance" label and Jobicy answers type=freelance /
# temporary with HTTP 400: a type a board can't filter on is filtered locally.
_HIMALAYAS_TYPES = {"full_time": "Full Time", "part_time": "Part Time", "contract": "Contractor",
                    "temporary": "Temporary", "internship": "Intern", "other": "Other,Volunteer"}
_JOBICY_TYPES = {"full_time": "full-time", "part_time": "part-time", "contract": "contract",
                 "internship": "internship"}


def _remote_location(scope: list[str]) -> str:
    """A remote job's location text for the shared matcher: "Remote" plus where
    the hire may live, so a "remote" filter and a country filter both match."""
    return f"Remote ({', '.join(scope)})" if scope else "Remote"


def _keyword_queries(keywords: list[str], name: str) -> tuple[list[str], list[str]]:
    """(queries, warnings): one per keyword alternative, capped; [""] = browse."""
    warnings = [f"{name}: searched only the first {_BOARD_MAX_SEARCHES} keywords"] \
        if len(keywords) > _BOARD_MAX_SEARCHES else []
    return keywords[:_BOARD_MAX_SEARCHES] or [""], warnings


def parse_himalayas_jobs(data: dict) -> list[dict]:
    jobs = []
    for j in data.get("jobs") or []:
        url = j.get("guid") or j.get("applicationLink") or ""
        if not url:
            continue
        # An empty restriction list is how Himalayas marks a worldwide job.
        scope = [c for c in j.get("locationRestrictions") or [] if c] or ["Worldwide"]
        jobs.append({
            "title": (j.get("title") or "").strip(), "company": (j.get("companyName") or "").strip(),
            "company_slug": (j.get("companySlug") or "").strip(),
            "location": _remote_location(scope), "url": url,
            "apply_url": j.get("applicationLink") or "", "html": j.get("description") or "",
            "job_types": [j["employmentType"]] if j.get("employmentType") else [],
            "remote_scope": scope,
        })
    return jobs


def himalayas_source(client, keywords, locations, log: Callable = noop,
                     filters: ListingFilter = NO_FILTER) -> dict:
    """Himalayas' search API (``q`` = one keyword, 20 a page, ``page=`` for more).
    Its apply link points back at Himalayas and its job pages refuse scripts, so
    a listing is routed only when its text names an ATS link."""
    queries, warnings = _keyword_queries(keywords, "himalayas")
    # The job-type filter runs on Himalayas' side too (comma-separated labels),
    # so the 2-page budget is spent on jobs of the wanted type.
    # A type Himalayas can't name (freelance) means asking unfiltered: a
    # server-side filter would hide every listing that could still match.
    types = filters.employment_types
    wanted = ([] if any(t not in _HIMALAYAS_TYPES for t in types)
              else list(dict.fromkeys(_HIMALAYAS_TYPES[t] for t in types)))
    type_param = {"employment_type": ",".join(wanted)} if wanted else {}
    jobs: list[dict] = []
    seen: set[str] = set()
    for q in queries:
        for page in range(1, _HIMALAYAS_MAX_PAGES + 1):
            params = {**({"q": q} if q else {}), "page": page, **type_param}
            resp = client.get(_HIMALAYAS, params=params)
            resp.raise_for_status()
            data = resp.json()
            batch = parse_himalayas_jobs(data)
            for j in batch:
                if j["url"] not in seen:
                    seen.add(j["url"])
                    jobs.append(j)
            if len(data.get("jobs") or []) < 20:     # raw count: a URL-less job isn't the end
                break
    out = _board_jobs("himalayas", "Himalayas", jobs, keywords, locations, log, filters=filters)
    out["warnings"] = warnings
    return out


def parse_jobicy_jobs(data: dict) -> list[dict]:
    jobs = []
    for j in data.get("jobs") or []:
        url = j.get("url") or ""
        if not url:
            continue
        # jobGeo is one comma-separated string: "Canada,  France,  UK" / "Anywhere".
        scope = _scope_list(j.get("jobGeo"))
        types = j.get("jobType") or []
        jobs.append({
            "title": html.unescape(j.get("jobTitle") or "").strip(),
            "company": html.unescape(j.get("companyName") or "").strip(),
            "company_slug": (j.get("companySlug") or "").strip(),
            "location": _remote_location(scope), "url": url,
            "html": j.get("jobDescription") or "",
            "job_types": [types] if isinstance(types, str) else [t for t in types if t],
            "remote_scope": scope,
        })
    return jobs


def jobicy_source(client, keywords, locations, log: Callable = noop,
                  filters: ListingFilter = NO_FILTER) -> dict:
    """Jobicy's jobs API (``tag`` = one keyword, up to 50). Jobicy asks that
    applications go through the job URL it gives, so unrouted listings link
    back to it."""
    queries, warnings = _keyword_queries(keywords, "jobicy")
    # Jobicy filters one type per request (``type=``): one request per wanted
    # type it knows, plus one unfiltered request (filtered locally) for the rest.
    types = list(dict.fromkeys(_JOBICY_TYPES[t] for t in filters.employment_types if t in _JOBICY_TYPES))
    if not types or any(t not in _JOBICY_TYPES for t in filters.employment_types):
        types.append(None)
    requests = [(q, t) for q in queries for t in types]
    if len(requests) > _BOARD_MAX_SEARCHES:
        warnings.append(f"jobicy: searched only {_BOARD_MAX_SEARCHES} keyword / job-type pairs")
        requests = requests[:_BOARD_MAX_SEARCHES]
    jobs: list[dict] = []
    seen: set[str] = set()
    for q, t in requests:
        params = {"count": _JOBICY_COUNT, **({"tag": q} if q else {}), **({"type": t} if t else {})}
        resp = client.get(_JOBICY, params=params)
        resp.raise_for_status()
        for j in parse_jobicy_jobs(resp.json()):
            if j["url"] not in seen:
                seen.add(j["url"])
                jobs.append(j)
    out = _board_jobs("jobicy", "Jobicy", jobs, keywords, locations, log, filters=filters)
    out["warnings"] = warnings
    return out


def _decoded_html(text: str) -> str:
    """Some Arbeitnow descriptions come entity-encoded (``&lt;a href=…&gt;``);
    decode those so links are read as anchors, with their anchor text."""
    return html.unescape(text) if "&lt;" in text else text


def parse_arbeitnow_jobs(data: dict) -> list[dict]:
    jobs = []
    for j in data.get("data") or []:
        url = j.get("url") or ""
        if not url:
            continue
        where = (j.get("location") or "").strip()
        if j.get("remote"):
            # A remote job's location is the employer's office, not where the
            # hire may live: shown in the location text, but no hire scope.
            scope = []
            location = f"Remote ({where})" if where and where.lower() not in ("remote", "homeoffice") else "Remote"
        else:
            # Onsite. Never let an empty location fall through to the shared
            # matcher's "remote" default: Arbeitnow is a German board.
            scope, location = [], where or "Germany"
        jobs.append({
            "onsite": not j.get("remote"),
            "title": (j.get("title") or "").strip(), "company": (j.get("company_name") or "").strip(),
            "location": location, "url": url, "html": _decoded_html(j.get("description") or ""),
            "job_types": [t for t in j.get("job_types") or [] if t],
            "remote_scope": scope,
        })
    return jobs


def arbeitnow_source(client, keywords, locations, log: Callable = noop,
                     filters: ListingFilter = NO_FILTER) -> dict:
    """Arbeitnow's job-board API: the newest pages (no search parameter), matched
    locally. Mostly onsite jobs in Germany / Europe, some remote."""
    jobs: list[dict] = []
    seen: set[str] = set()
    for page in range(1, _ARBEITNOW_MAX_PAGES + 1):
        resp = client.get(_ARBEITNOW, params={"page": page})
        resp.raise_for_status()
        data = resp.json()
        for j in parse_arbeitnow_jobs(data):
            if j["url"] not in seen:
                seen.add(j["url"])
                jobs.append(j)
        if not (data.get("links") or {}).get("next"):
            break
    return _board_jobs("arbeitnow", "Arbeitnow", jobs, keywords, locations, log, filters=filters)


_WN_MAX_REDIRECTS = 20      # employer links read per run (one GET each, not followed)


def parse_working_nomads_jobs(data) -> list[dict]:
    jobs = []
    for j in data if isinstance(data, list) else []:
        url = (j.get("url") or "").strip()
        if not url:
            continue
        scope = _scope_list(j.get("location"))
        jobs.append({
            "title": (j.get("title") or "").strip(), "company": (j.get("company_name") or "").strip(),
            "location": _remote_location(scope), "url": url, "html": j.get("description") or "",
            "remote_scope": scope,
        })
    return jobs


def _employer_url(client, url: str) -> str:
    """Where a Working Nomads ``/job/go/<id>`` link sends you (its Location
    header, not followed), or "" when it stays on Working Nomads (a
    confirm-location page) or can't be read."""
    try:
        resp = client.get(url, follow_redirects=False)
    except Exception:  # noqa: BLE001 — the board link still works
        return ""
    target = (getattr(resp, "headers", {}) or {}).get("location", "") \
        if 300 <= getattr(resp, "status_code", 0) < 400 else ""
    return target if target.startswith("http") and "workingnomads.com" not in target else ""


def workingnomads_source(client, keywords, locations, log: Callable = noop,
                         filters: ListingFilter = NO_FILTER) -> dict:
    """Working Nomads' feed (its ~40 newest jobs, no search, matched locally).
    Its apply link redirects to the employer: for up to 20 matching listings the
    redirect is read (not followed), so an ATS link is applied to and any other
    employer page becomes the lead's link."""
    resp = client.get(_WORKING_NOMADS)
    resp.raise_for_status()
    jobs = parse_working_nomads_jobs(resp.json())
    wanted = [j for j in jobs if match_title(j["title"], j["location"], keywords, locations)
              and not filters.reject(normalize_job_types([], j["title"]), j["remote_scope"])]
    for j in wanted[:_WN_MAX_REDIRECTS]:
        target = _employer_url(client, j["url"])
        if not target:
            continue
        j["employer_url"] = target
        ref = detect_ats(target)
        if ref and ref.job_id:
            j["apply_url"] = target           # one ATS job: routed and applied to
        else:
            # An employer page, or a whole ATS board: applying to every job on
            # that board would go well past the one role listed, so it's a link.
            j["reason"] = "via Working Nomads — url is the employer's page its apply link leads to"
    return _board_jobs("workingnomads", "Working Nomads", jobs, keywords, locations, log, filters=filters)


# ── Seek / JobStreet (one platform, one search API) ──────────────────────────

# name → (site base URL, siteKey, label, country appended to job locations).
# JobStreet labels SG jobs "Central Region", so the country is added for the
# location filter. JobsDB HK / TH answer the API with HTTP 403 (bot wall) and
# job pages on every site are behind a challenge, so these are search-only.
SEEK_SITES = {
    "seek_au": ("https://au.seek.com", "AU-Main", "Seek AU", "Australia"),
    "seek_nz": ("https://nz.seek.com", "NZ-Main", "Seek NZ", "New Zealand"),
    "jobstreet_sg": ("https://sg.jobstreet.com", "SG-Main", "JobStreet SG", "Singapore"),
    "jobstreet_my": ("https://my.jobstreet.com", "MY-Main", "JobStreet MY", "Malaysia"),
    "jobstreet_ph": ("https://ph.jobstreet.com", "PH-Main", "JobStreet PH", "Philippines"),
    "jobstreet_id": ("https://id.jobstreet.com", "ID-Main", "JobStreet ID", "Indonesia"),
}
_SEEK_PAGE_SIZE = 50
_SEEK_MAX_SEARCHES = 5  # an undocumented API: keep the footprint small


def parse_seek_jobs(data: dict, base: str, country: str) -> list[dict]:
    jobs = []
    for j in data.get("data") or []:
        jid = str(j.get("id") or "")
        if not jid:
            continue
        labels = [loc.get("label") for loc in j.get("locations") or [] if loc.get("label")]
        where = "; ".join(labels)
        jobs.append({
            "job_id": jid,
            "title": (j.get("title") or "").strip(),
            "company": (j.get("companyName") or (j.get("advertiser") or {}).get("description") or "").strip(),
            "location": f"{where}, {country}" if where and country.lower() not in where.lower() else (where or country),
            "url": f"{base}/job/{jid}", "html": "",
            "job_types": [t for t in j.get("workTypes") or [] if isinstance(t, str)],
            "teaser": (j.get("teaser") or "").strip(),
            # Seek / JobStreet jobs are onsite unless they say otherwise.
            "onsite": not _REMOTE_TEXT.search(f"{where} {j.get('title') or ''} {j.get('teaser') or ''}"),
        })
    return jobs


def seek_search(client, name: str, keyword: str, where: str = "", page: int = 1,
                page_size: int = _SEEK_PAGE_SIZE) -> list[dict]:
    """One page of Seek's platform search on market ``name`` (a SEEK_SITES
    key), parsed by ``parse_seek_jobs``. Raises on an HTTP error."""
    base, site_key, _label, country = SEEK_SITES[name]
    params = {"siteKey": site_key, "keywords": keyword, "page": page, "pageSize": page_size}
    if where:
        params["where"] = where
    resp = client.get(f"{base}/api/jobsearch/v5/search", params=params)
    resp.raise_for_status()
    return parse_seek_jobs(resp.json(), base, country)


def _seek_source(name: str) -> Callable:
    label = SEEK_SITES[name][2]

    def source(client, keywords, locations, log: Callable = noop,
               filters: ListingFilter = NO_FILTER) -> dict:
        # One search per keyword (the API takes one), the first location as
        # Seek's own "where"; the shared matcher still filters what comes back.
        queries = keywords[:_SEEK_MAX_SEARCHES] or [""]
        jobs: list[dict] = []
        seen: set[str] = set()
        for kw in queries:
            for j in seek_search(client, name, kw, locations[0] if locations else ""):
                if j["url"] not in seen:
                    seen.add(j["url"])
                    jobs.append(j)
        out = _board_jobs(name, label, jobs, keywords, locations, log, filters=filters,
                          reason=f"via {label} — apply on {label.split()[0]} with your own account, "
                                 "or run the Seek Quick Apply automation (seek_apply); open url")
        if len(keywords) > _SEEK_MAX_SEARCHES:
            out["warnings"] = [f"{name}: searched only the first {_SEEK_MAX_SEARCHES} keywords"]
        return out

    source.__name__ = f"{name}_source"
    return source


SOURCES: dict[str, Callable] = {
    "hn": hn_source,
    "remoteok": remoteok_source,
    "remotive": remotive_source,
    "weworkremotely": weworkremotely_source,
    "himalayas": himalayas_source,
    "jobicy": jobicy_source,
    "arbeitnow": arbeitnow_source,
    "workingnomads": workingnomads_source,
    **{name: _seek_source(name) for name in SEEK_SITES},
}
_ALIASES = {"hackernews": "hn", "hacker_news": "hn", "hn_hiring": "hn", "whoishiring": "hn", "remote_ok": "remoteok",
            "wwr": "weworkremotely", "we_work_remotely": "weworkremotely",
            "himalayas_app": "himalayas", "arbeit_now": "arbeitnow", "working_nomads": "workingnomads",
            "seek": "seek_au", "seek_australia": "seek_au", "seek_new_zealand": "seek_nz",
            "jobstreet_singapore": "jobstreet_sg", "jobstreet_malaysia": "jobstreet_my",
            "jobstreet_philippines": "jobstreet_ph", "jobstreet_indonesia": "jobstreet_id"}


def resolve_sources(names: list[str]) -> tuple[list[str], list[str]]:
    """(known source names, unknown names) from user input."""
    known, unknown = [], []
    for n in names:
        key = re.sub(r"[\s-]+", "_", n.strip().lower())
        key = _ALIASES.get(key, key)
        if key in SOURCES:
            if key not in known:
                known.append(key)
        elif key:
            unknown.append(n)
    return known, unknown


def _call_source(fn: Callable, client, keywords, locations, log, filters: ListingFilter) -> dict:
    """``fn`` with ``filters`` when it takes them. Sources written before the
    filter existed (plugins, test doubles) keep working, unfiltered."""
    import inspect
    if filters.active:
        try:
            takes = "filters" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            takes = False
        if takes:
            return fn(client, keywords, locations, log, filters=filters)
    return fn(client, keywords, locations, log)


def collect(client, names: list[str], keywords: list[str], locations: list[str],
            log: Callable = noop, filters: ListingFilter = NO_FILTER) -> dict:
    """Run every named source; merge refs (deduped) and manual leads (deduped
    by link / e-mail and title). A failing source becomes a warning, never an error.
    ``filters`` (job type / remote scope) apply inside each source, before any
    listing is routed; the counts of what they dropped come back as
    ``filtered_by_type`` / ``filtered_by_scope``."""
    known, unknown = resolve_sources(names)
    refs: list[BoardRef] = []
    manual: list[dict] = []
    warnings = [f"unknown source '{n}' (use: {', '.join(SOURCES)})" for n in unknown]
    seen_manual: set[tuple[str, str]] = set()
    by_type = by_scope = 0
    for name in known:
        try:
            out = _call_source(SOURCES[name], client, keywords, locations, log, filters)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{name}: source unavailable ({exc})")
            log(f"⚠ {name}: source unavailable ({exc})")
            continue
        refs.extend(r for r in out["refs"] if r not in refs)
        for m in out["manual"]:
            # Link + title: one employer page (a Working Nomads redirect) can
            # front several roles, while the same role on two boards still
            # collapses into one lead.
            link = m.get("url") or m.get("email") or m.get("source_url")
            key = (link, " ".join((m.get("title") or "").lower().split()))
            if link and key not in seen_manual:
                seen_manual.add(key)
                manual.append({**m, "status": "manual"})
        warnings.extend(out.get("warnings") or [])
        by_type += (out.get("filtered") or {}).get("type", 0)
        by_scope += (out.get("filtered") or {}).get("scope", 0)
    return {"refs": refs, "manual": manual, "warnings": warnings,
            "filtered_by_type": by_type, "filtered_by_scope": by_scope}
