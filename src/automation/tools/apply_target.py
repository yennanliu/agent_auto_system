"""
Where does an "apply on the company's site" job really get applied to?

``resolve_external`` takes the ``external[]`` rows of a LinkedIn scan and gives
each a verdict, using the checks ``ats_apply`` already trusts:

  1. ``detect_ats`` on the apply URL itself;
  2. the employer's page: redirects followed, the one ATS job it names
     (``ats_paste.resolve_pasted_link``);
  3. the employer's ATS board, found by company name (``ats_resolver``) or
     named by the URL, when it lists the same title in the same place.

Verdicts (``status``): ``auto`` — ``ats_apply`` can take it; ``needs_account`` —
Workday, which wants an account per employer; ``manual`` — by hand, with the
``reason``. ``via`` says which check decided. Only a single job is ever
accepted, never a whole board. LinkedIn itself is never requested.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from src.automation.tools.ats_common import noop
from src.automation.tools.ats_paste import MAX_PASTED_FETCHES, resolve_pasted_link
from src.automation.tools.ats_resolver import enabled, pick_job, resolve_employers
from src.automation.tools.ats_router import BoardRef, detect_ats, parse_board_ref

AUTO, NEEDS_ACCOUNT, MANUAL = "auto", "needs_account", "manual"
# Discovered by ats_apply but applied to by hand.
_BY_HAND = {"personio": "Personio", "bamboohr": "BambooHR"}
_WORKERS = 6


def board_entry(ref: BoardRef) -> str:
    """``ref`` as an entry for ``ats_apply``'s ``boards``; "" when it can't be
    written so that it reads back as the same job."""
    text = f"{ref.platform}:{ref.company}/{ref.job_id}"
    if ref.platform == "lever" and ref.region == "eu":
        text = f"https://jobs.eu.lever.co/{ref.company}/{ref.job_id}"
    return text if ref.job_id and parse_board_ref(text) == ref else ""


def _decide(row: dict, ref: BoardRef, via: str, entry: str = "") -> None:
    entry = entry or board_entry(ref)
    row.update(ats=ref.platform, via=via, ref=entry, reason="")
    if ref.platform in _BY_HAND:
        row.update(status=MANUAL, reason=f"{_BY_HAND[ref.platform]} applications are finished by hand")
    elif not entry:
        row.update(status=MANUAL, reason=f"{ref.platform} job link not understood")
    elif ref.platform == "workday":
        row.update(status=NEEDS_ACCOUNT, reason="Workday needs an account at this employer")
    else:
        row.update(status=AUTO)
    row["ats_supported"] = row["status"] == AUTO


def _from_pages(rows: list[dict], client, log: Callable) -> None:
    """Check 2. Sites are read in parallel, one request at a time per site."""
    todo = rows[:MAX_PASTED_FETCHES]
    for row in rows[MAX_PASTED_FETCHES:]:
        row["reason"] = f"not checked: over {MAX_PASTED_FETCHES} employer pages in this run"
    sites: dict[str, list[dict]] = {}
    for row in todo:
        sites.setdefault(urlparse(row["apply_url"]).hostname or "", []).append(row)

    def read(group: list[dict]) -> list[tuple[dict, BoardRef | None, dict | None]]:
        # No run log in worker threads: an aborted run is raised from log().
        return [(row, *resolve_pasted_link(client, row["apply_url"], noop)) for row in group]

    log(f"Reading {len(todo)} employer page(s) for the ATS behind them...")
    with ThreadPoolExecutor(_WORKERS) as pool:
        for group in pool.map(read, sites.values()):
            for row, ref, lead in group:
                if ref:
                    _decide(row, ref, "employer page")
                else:
                    row["reason"] = (lead or {}).get("reason", "")


def _from_boards(rows: list[dict], client, adapters: dict, discover: Callable, log: Callable,
                 warnings: list[str]) -> None:
    """Check 3: a board the URL names, else the one found by company name."""
    by_name = []
    listed: dict[BoardRef, list[dict]] = {}
    for row in rows:
        board = detect_ats(row["apply_url"])
        if not (board and board.platform in adapters):
            by_name.append(row)
            continue
        if board not in listed:
            try:
                listed[board] = discover(adapters[board.platform], client, board)
            except Exception as exc:  # noqa: BLE001 — a lookup aid: the row stays manual
                listed[board] = []
                warnings.append(f"{board.platform}:{board.company}: could not list jobs ({exc})")
        job = pick_job(listed[board], row.get("title", ""), row.get("location", ""))
        if job:
            _decide(row, BoardRef(board.platform, board.company, str(job["job_id"]), board.region),
                    "board + title")
    if not (by_name and enabled()):
        return
    leads = [{"source": "linkedin", "company": r.get("company", ""), "title": r.get("title", ""),
              "location": r.get("location", ""), "url": r["apply_url"], "row": r} for r in by_name]
    found = resolve_employers(client, leads, adapters, discover, log=log)
    warnings.extend(found["warnings"])
    for ref, lead in found["leads"].items():
        _decide(lead["row"], ref, "company + title")


def resolve_external(result: dict, *, log: Callable | None = None, client=None,
                     adapters: dict | None = None, discover: Callable | None = None) -> dict:
    """Add a verdict to every ``external[]`` row of a LinkedIn result, in place,
    and rebuild ``ats_boards`` from the ``auto`` ones. Never raises for a lookup
    failure: the rows it couldn't settle stay ``manual``."""
    import httpx

    from src.automation.tools.ats_apply_tool import USER_AGENT, _adapters, discover_with_hint

    log = log or noop
    rows = result.get("external") or []
    warnings: list[str] = []
    for row in rows:
        url = row.get("apply_url") or ""
        row.update(status=MANUAL, via="", ref="", ats_supported=False,
                   reason="no supported ATS found — apply on the employer's site")
        ref = detect_ats(url)
        if ref and ref.job_id:
            # Handed over as LinkedIn gave it; a comma would split the list.
            _decide(row, ref, "apply link", url.replace(",", "%2C"))

    def left() -> list[dict]:
        return [r for r in rows if not r["via"] and r.get("apply_url")]

    owns = client is None
    client = client or httpx.Client(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    try:
        if pages := [r for r in left() if not detect_ats(r["apply_url"])]:
            _from_pages(pages, client, log)
        if rest := left():
            _from_boards(rest, client, _adapters() if adapters is None else adapters,
                         discover or discover_with_hint, log, warnings)
    except Exception as exc:  # noqa: BLE001 — never lose the scan over a lookup aid
        warnings.append(f"looking up employers' ATS failed ({type(exc).__name__}: {exc}); "
                        "the remaining external jobs stay manual")
    finally:
        if owns:
            client.close()

    def entries(status: str) -> str:
        return ",".join(dict.fromkeys(r["ref"] for r in rows if r["status"] == status))

    counts = {s: sum(r["status"] == s for r in rows) for s in (AUTO, NEEDS_ACCOUNT, MANUAL)}
    result.update(external_by_status=counts, ats_boards=entries(AUTO),
                  needs_account_boards=entries(NEEDS_ACCOUNT))
    result["warnings"] = (list(result.get("warnings") or []) + warnings)[:50]
    text = (f"External jobs: {counts[AUTO]} ready for ats_apply, {counts[NEEDS_ACCOUNT]} need a "
            f"Workday account, {counts[MANUAL]} to apply to by hand.")
    result["summary"] = f"{result.get('summary', '')} {text}".strip()
    log(text)
    return result
