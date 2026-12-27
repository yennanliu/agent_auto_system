"""
Links a person pasted into ``ats_apply``'s ``boards``.

The workflow: browse a job board (Indeed, …) yourself, click through to the
employer, and paste where you land. ``split_boards`` reads such a paste (one
link per line, or links inside copied text) and ``resolve_pasted_link`` handles
the links that aren't an ATS URL:

  * **a job board's own page** (Indeed, LinkedIn, 104, …) is NEVER requested.
    Indeed's terms (section 21, https://tw.indeed.com/legal?hl=en) forbid automated
    access; the link comes back as a manual lead saying what to paste instead;
  * **an employer's careers page** is fetched once and searched for the ONE ATS
    job it is about. A page that only names a whole board, or several jobs,
    stays a manual lead: the person picked one job, not the company.

With ``boards=True`` (the run's ``expand_career_pages`` switch) such a page is
read as the ONE board it names (``page_board``) and comes back as a board ref:
the caller filters that board by the run's keywords like any pasted board.
"""
import dataclasses
import html
import re
from collections.abc import Callable
from urllib.parse import parse_qs, urljoin, urlparse

from src.automation.tools.tw_association_tool import _reject_reason
from src.jobapply.tools.ats_resolver import _BROWSER_UA, SITE_MAX_BYTES
from src.jobapply.tools.ats_router import _UUID_RE, BoardRef, detect_ats, parse_board_ref
from src.jobapply.tools.ats_sources import _APPLY_SIGNAL, _URL_RE, _links

MAX_PASTED_FETCHES = 30     # employer pages fetched per run
_MAX_REDIRECTS = 5

# Registrable domain → what to do with a link to it. Never requested.
_USE_EMPLOYER_LINK = ("open the job yourself, click through to the employer's site and paste "
                      "that link instead")
JOB_BOARDS = {
    "indeed.com": f"Indeed doesn't allow automated access — {_USE_EMPLOYER_LINK}",
    "linkedin.com": f"LinkedIn job — use LinkedIn Easy Apply, or {_USE_EMPLOYER_LINK}",
    "104.com.tw": f"104 job — use the 104 automation, or {_USE_EMPLOYER_LINK}",
    "seek.com": f"Seek job — use Seek Quick Apply, or {_USE_EMPLOYER_LINK}",
    "seek.com.au": f"Seek job — use Seek Quick Apply, or {_USE_EMPLOYER_LINK}",
    "seek.co.nz": f"Seek job — use Seek Quick Apply, or {_USE_EMPLOYER_LINK}",
    "jobstreet.com": f"JobStreet job — use Seek Quick Apply, or {_USE_EMPLOYER_LINK}",
    "glassdoor.com": f"Glassdoor page — {_USE_EMPLOYER_LINK}",
}

_GH_TOKEN = re.compile(
    r"greenhouse\.io/(?:embed/job_(?:board|app)(?:/js)?\?(?:[^\"'\s<>]*?&)?for=|v1/boards/)([A-Za-z0-9_-]+)", re.I)
_ASHBY_PAGE = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)/embed", re.I)
# Greenhouse hosts whose first path segment is a board token. Its other hosts
# (www, boards-api, …) parse as a "board" named after the path: never trusted.
_GH_BOARD_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io",
                   "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"}
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def is_url(text: str) -> bool:
    return text.lower().startswith(("http://", "https://"))


def split_boards(text: str) -> list[str]:
    """The entries of a ``boards`` value: comma / semicolon / line separated,
    and links or ``platform:token`` found inside a line of other text
    ("Backend Engineer - Acme https://jobs.lever.co/…"). A piece with nothing
    usable is kept whole so the run can report it. Repeats are dropped."""
    out: list[str] = []
    for piece in re.split(r"[,\n\r;]", text or ""):
        piece = piece.strip()
        if not piece:
            continue
        # Sentence punctuation too: "…/<uuid>." no longer reads as a job id, and
        # the ref would widen from that one job to the company's whole board.
        words = [w.lstrip("<([\"'").rstrip(">)]\"'.,:!?") for w in piece.split()]
        for entry in [w for w in words if is_url(w) or parse_board_ref(w)] or [piece]:
            if entry not in out:
                out.append(entry)
    return out


def job_board_reason(url: str) -> str:
    """Why this link must be handled by hand, or "" when it isn't a job board's."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return next((why for domain, why in JOB_BOARDS.items()
                 if host == domain or host.endswith("." + domain)), "")


def fetch_employer_page(client, url: str) -> tuple[str, str]:
    """``(final url, html)``. Redirects are followed by hand so each hop is
    checked first: one that reaches an ATS or a job board is returned without
    being requested (html ""), and a non-public address raises ValueError."""
    for _ in range(_MAX_REDIRECTS + 1):
        if detect_ats(url) or job_board_reason(url):
            return url, ""
        if why := _reject_reason(url):
            raise ValueError(why)
        with client.stream("GET", url, follow_redirects=False, headers={
                "User-Agent": _BROWSER_UA, "Accept": "text/html,*/*;q=0.8"}) as resp:
            if resp.is_redirect:
                url = urljoin(url, resp.headers.get("location", ""))
                continue
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) >= SITE_MAX_BYTES:
                    break
            return url, body[:SITE_MAX_BYTES].decode(resp.encoding or "utf-8", errors="replace")
    raise ValueError("too many redirects")


def page_job(url: str, page: str) -> BoardRef | None:
    """The one ATS job an employer's page is about, or None when unsure."""
    q = parse_qs(urlparse(url).query)
    text = html.unescape(page).replace("\\/", "/")
    # The job id is in the page's own address; the embed says whose board.
    gh_jid = (q.get("gh_jid") or [""])[0]
    if gh_jid.isdigit():
        tokens = {t.lower() for t in _GH_TOKEN.findall(text)}
        if len(tokens) == 1:
            return BoardRef("greenhouse", tokens.pop(), gh_jid)
    ashby_jid = (q.get("ashby_jid") or [""])[0]
    if _UUID_RE.match(ashby_jid):
        names = {n.lower(): n for n in _ASHBY_PAGE.findall(text)}
        if len(names) == 1:
            return BoardRef("ashby", next(iter(names.values())), ashby_jid.lower())
    if gh_jid or ashby_jid:
        return None     # the address names a job; another link on the page isn't it
    # Otherwise: exactly one ATS job presented as how to apply.
    jobs = {r for u in _links(page, need=_APPLY_SIGNAL) if (r := detect_ats(u)) and r.job_id}
    if len(jobs) > 1:
        # "Related jobs" beside the one the page is about: the page's own address
        # carries that job's requisition number (…/job-details/R00353094).
        ids = re.findall(r"[a-z]{0,4}\d{5,}", urlparse(url).path.lower())
        jobs = {r for r in jobs if any(re.search(rf"(?<![a-z0-9]){i}(?!\d)", r.job_id.lower().replace("_", " "))
                                       for i in ids)}
    return jobs.pop() if len(jobs) == 1 else None


def page_board(url: str, page: str) -> BoardRef | None:
    """The one ATS board an employer's page lists its jobs on, or None when it
    names no board or more than one company's (a page about several employers
    doesn't say whose jobs the person meant). ``url`` is where the fetch ended:
    a redirect that lands on a board is that board."""
    found: dict[tuple, BoardRef] = {}

    def add(ref: BoardRef | None) -> None:
        if ref and ref.company:
            found.setdefault((ref.platform, ref.company.lower(), ref.region),
                             dataclasses.replace(ref, job_id=""))
    add(detect_ats(url))
    text = html.unescape(page).replace("\\/", "/")
    for token in _GH_TOKEN.findall(text):
        add(BoardRef("greenhouse", token.lower()))
    for name in _ASHBY_PAGE.findall(text):
        add(BoardRef("ashby", name))
    # Every address in the page source: script / iframe embeds and JSON count
    # too, as most careers pages list their jobs from script.
    for m in _URL_RE.finditer(text):
        link = m.group(0)
        host = (urlparse(link).hostname or "").lower()
        if host.endswith("greenhouse.io") and (host not in _GH_BOARD_HOSTS or "/embed/" in link):
            continue    # embeds were read above, by their for= token
        if host == "jobs.ashbyhq.com" and "/embed" in link:
            continue
        add(detect_ats(link))
    return next(iter(found.values())) if len(found) == 1 else None


def _site(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def greenhouse_job_by_domain(client, url: str, gh_jid: str) -> BoardRef | None:
    """The Greenhouse job behind ``acme.com/…?gh_jid=N`` when the page doesn't
    name its board: ask Greenhouse for job N on the board called like the domain
    (``acme``). Accepted only when Greenhouse says that job is published on this
    very site, so a different company's board of the same name never matches."""
    site = _site(url)
    for label in reversed(site.split(".")[:-1]):
        if label in ("com", "co", "careers", "jobs"):
            continue
        try:
            resp = client.get(f"https://boards-api.greenhouse.io/v1/boards/{label}/jobs/{gh_jid}")
            home = _site(resp.json().get("absolute_url") or "") if resp.status_code == 200 else ""
        except Exception:  # noqa: BLE001 — a lookup aid: a failure leaves the link manual
            return None
        if home and (home == site or home.endswith("." + site) or site.endswith("." + home)):
            return BoardRef("greenhouse", label, gh_jid)
    return None


def resolve_pasted_link(client, url: str, log: Callable, *,
                        boards: bool = False) -> tuple[BoardRef | None, dict | None]:
    """``(job ref, None)`` or ``(None, manual lead)`` for a pasted non-ATS link.
    With ``boards``, a page that names one whole board instead of one job gives
    ``(board ref, None)`` (``job_id`` ""): the caller must filter that board."""
    title = ""
    reason = job_board_reason(url)
    if not reason:
        try:
            final, page = fetch_employer_page(client, url)
        except Exception as exc:  # noqa: BLE001 — one bad link never fails the run
            reason = f"couldn't read the page ({exc}) — apply on the employer's site"
        else:
            ref = detect_ats(final)
            if page:
                # A redirect to a prettier address can drop the job id
                # (mongodb.com): the pasted one still says which job it is.
                q = parse_qs(urlparse(url).query)
                gh_jid = (q.get("gh_jid") or [""])[0]
                job_url = url if gh_jid or q.get("ashby_jid") else final
                ref = page_job(job_url, page)
                if ref is None and gh_jid.isdigit():
                    ref = greenhouse_job_by_domain(client, url, gh_jid)
            if ref and ref.job_id:
                log(f"{url} → {ref.platform}:{ref.company}/{ref.job_id}")
                return ref, None
            reason = job_board_reason(final)
            board = None if reason else page_board(final, page)
            if board and boards:
                log(f"{url} → {board.platform}:{board.company} (whole board, filtered by keywords)")
                return board, None
            if board:
                reason = (f"this page lists the whole {board.platform}:{board.company} board, not one "
                          "job — paste one job's link, or turn on careers-page expansion with role keywords")
            reason = reason or (
                "no single supported ATS job found on this page — apply on the employer's site")
            if m := _TITLE.search(page):
                title = " ".join(html.unescape(m.group(1)).split())[:120]
    log(f"⚠ {url}: {reason}")
    return None, {"source": "pasted link", "company": urlparse(url).hostname or "", "title": title,
                  "location": "", "url": url, "email": "", "source_url": url,
                  "status": "manual", "reason": reason}
