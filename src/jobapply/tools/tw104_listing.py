"""104.com.tw job search: the search URL, filters, and reading one listing page.
"""
from collections.abc import Callable

from src.jobapply.tools import tw104_pacing as pacing
from src.jobapply.tools.tw104_session import _BASE, _SEARCH

# ── search / listing ─────────────────────────────────────────────────────────

def _search_url(keyword: str, area: str, order: str, page_num: int,
                remote: bool = False, part_time: bool = False) -> str:
    from urllib.parse import urlencode
    params = {"keyword": keyword, "order": order or "1", "page": page_num}
    if area:
        params["area"] = area
    if remote:
        # 104's remote-work filter: 1=完全遠端, 2=部分遠端. We request fully remote.
        params["remoteWork"] = "1"
    if part_time:
        # 104's 工作性質 filter (`ro`): 0=不限, 1=全職, 2=兼職. We request 兼職.
        params["ro"] = "2"
    return f"{_SEARCH}?{urlencode(params)}"


def _collect_page_jobs(page, keyword: str, area: str, order: str, page_num: int,
                       log: Callable, warnings: list,
                       remote: bool = False, part_time: bool = False,
                       navigate: bool = True) -> list[dict] | None:
    """Job cards on a single listing page. Scrolls to trigger 104's lazy load,
    then reads each card's job id / title / company / already-applied flag.

    Returns [{job_id, url, title, company, applied}], deduped by job id — or
    None if the page could not be read (transient load/parse failure). None is
    distinct from []: [] means the page loaded but had no jobs (end of results),
    so the caller stops; None means "try the next page" — a transient blip must
    not look like the end of the listing and abort the whole run.
    The goto is the one unguarded external call; retry a few times first.
    Every goto waits for its slot in the request budget shared by all runs
    (tw104_pacing). ``navigate=False`` reads the page already open (the run's
    login check just loaded page 1 — loading it twice is a wasted request)."""
    url = _search_url(keyword, area, order, page_num, remote, part_time)
    for attempt in range(3):
        try:
            if navigate or attempt:
                pacing.pace(log)
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            # 104's listing is a Vue SPA: the job cards are rendered client-side
            # *after* domcontentloaded, so a fixed short wait races the render and
            # reads zero anchors. Wait for the first job link to actually appear.
            # Best-effort — a page with genuinely no results legitimately never
            # renders one, so a timeout here is not an error (we fall through and
            # the scroll loop below reads 0 → caller treats it as end-of-results).
            try:
                page.wait_for_selector("a[href*='/job/']", timeout=15000)
            except Exception:  # noqa: BLE001
                page.wait_for_timeout(1500)
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                warnings.append(f"page {page_num}: failed to load after 3 tries ({exc})")
                log(f"⚠ Page {page_num}: failed to load after 3 attempts ({exc})")
                return None
            log(f"⚠ Page {page_num}: load attempt {attempt + 1} failed, retrying ({exc})")
            page.wait_for_timeout(2000)

    prev = -1
    for _ in range(8):
        try:
            count = page.locator("a[href*='/job/']").count()
        except Exception:  # noqa: BLE001
            count = 0
        # Only treat a settled count as "fully loaded" once cards have actually
        # appeared. A stable *zero* means the SPA hasn't rendered yet (or this is
        # a truly empty page) — never break on it, or a slow render looks like the
        # end of the listing and aborts the whole run.
        if count == prev and count > 0:
            break
        prev = count
        try:
            page.evaluate("() => window.scrollBy(0, 3000)")
        except Exception:  # noqa: BLE001
            try:
                page.mouse.wheel(0, 3000)
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(1000)

    # Extract one row per job link, reading the enclosing card for company +
    # 已應徵 state. Done in the page context in one pass for speed/robustness.
    try:
        rows = page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                const anchors = Array.from(document.querySelectorAll("a[href*='/job/']"));
                for (const a of anchors) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/job\\/([0-9a-z]+)/i);
                    if (!m) continue;
                    const id = m[1].toLowerCase();
                    if (seen.has(id)) continue;
                    // walk up to the card container
                    let card = a;
                    for (let i = 0; i < 6 && card && card.parentElement; i++) {
                        const cls = (card.className || '') + '';
                        if (/job-list-container|job-summary|b-block--top/i.test(cls)) break;
                        card = card.parentElement;
                    }
                    const cardText = (card && card.innerText) || a.innerText || '';
                    const title = (a.getAttribute('title') || a.innerText || '').trim();
                    let company = '';
                    if (card) {
                        const c = card.querySelector("a[href*='/company/'], [class*='company']");
                        if (c) company = (c.getAttribute('title') || c.innerText || '').trim();
                    }
                    seen.add(id);
                    out.push({
                        job_id: id,
                        href,
                        title: title.slice(0, 200),
                        company: company.slice(0, 120),
                        applied: cardText.indexOf('已應徵') !== -1,
                    });
                }
                return out;
            }"""
        )
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"page {page_num}: could not read job cards ({exc})")
        log(f"⚠ Page {page_num}: could not read job cards ({exc})")
        return None

    jobs = []
    for r in rows or []:
        href = r.get("href") or ""
        full = href if href.startswith("http") else _BASE + href
        jobs.append({
            "job_id": r.get("job_id", ""),
            "url": full.split("?")[0],
            "title": r.get("title", "") or r.get("job_id", ""),
            "company": r.get("company", ""),
            "applied": bool(r.get("applied")),
        })
    log(f"Page {page_num}: found {len(jobs)} job(s)")
    return jobs


# 104 sits behind a bot-protection service. Under load it answers a search
# request with an interstitial ("此網站使用安全服務抵禦惡意機器人 …") instead of the
# listing: a page with no job cards, which is not the end of the listing. The
# interstitial is the one positive signal that tells the two apart, so an empty
# page *without* it is still trusted as the real end (or a keyword with no
# results) and costs no extra wait.
# "載入頁面失敗" is the listing SPA's own error page when its data call is refused
# under the same block — the page shell loads, the job list never does.
_BOT_CHALLENGE_MARKERS = ("抵禦惡意機器人", "確認您不是機器人", "載入頁面失敗")


_CHALLENGE_REREADS = 2  # re-reads of a challenged page, each after a shared cooldown


def _bot_challenged(page) -> bool:
    """True when the page is 104's bot-protection interstitial, not a listing."""
    try:
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(text, str) and any(m in text for m in _BOT_CHALLENGE_MARKERS)
