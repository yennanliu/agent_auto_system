"""Greenhouse board parsing and job discovery over the public JSON API.
"""
import re
from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

from src.jobapply.core.board import BoardMissing, board_response
from src.jobapply.tools.ats_common import (
    countries_in,  # noqa: F401 — re-exported for callers / tests
    expand_keywords,  # noqa: F401 — re-exported for callers / tests
    interleave,
    job_countries,  # noqa: F401 — re-exported for callers / tests
    match_title,
)

_API = "https://boards-api.greenhouse.io/v1/boards"


_EMBED_APP = "https://job-boards.greenhouse.io/embed/job_app?for={token}&token={job_id}"


_HOSTED_JOB = "https://job-boards.greenhouse.io/{token}/jobs/{job_id}"


_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


_GH_HOSTS = ("greenhouse.io",)


# ── board parsing / discovery (JSON API) ─────────────────────────────────────

def parse_board_ref(ref: str) -> tuple[str, str] | None:
    """A board token (and optional job id) from whatever the user pasted.

    Accepts a bare token (``figma``), a board URL
    (``https://boards.greenhouse.io/figma``, ``job-boards.greenhouse.io/figma``),
    a job URL (``…/figma/jobs/5426468004``) or an embed URL
    (``…/embed/job_board?for=figma``, ``…/embed/job_app?for=figma&token=123``).
    Returns ``(token, job_id)`` with job_id ``""`` for a whole board, or None
    when the input isn't a recognisable Greenhouse board."""
    ref = (ref or "").strip().strip("/")
    if not ref:
        return None
    if "://" not in ref and "/" not in ref and "." not in ref:
        return (ref.lower(), "") if _TOKEN_RE.match(ref) else None
    if "://" not in ref:
        ref = "https://" + ref
    u = urlparse(ref)
    host = u.netloc.lower().split(":")[0]
    if not any(host == h or host.endswith("." + h) for h in _GH_HOSTS):  # not evilgreenhouse.io
        return None
    q = parse_qs(u.query)
    parts = [p for p in u.path.split("/") if p]
    if parts and parts[0] == "embed":
        token = (q.get("for") or [""])[0]
        job_id = (q.get("token") or [""])[0]
    else:
        token = parts[0] if parts else ""
        job_id = parts[2] if len(parts) >= 3 and parts[1] == "jobs" else ""
    job_id = job_id or (q.get("gh_jid") or [""])[0]
    if not token or not _TOKEN_RE.match(token):
        return None
    return token.lower(), job_id if job_id.isdigit() else ""


def match_job(job: dict, keywords: list[str], locations: list[str]) -> bool:
    """``ats_common.match_title`` on a Job Board API job dict."""
    return match_title(job.get("title") or "", (job.get("location") or {}).get("name") or "",
                       keywords, locations)


def discover_jobs(client, boards: list[str], keywords: list[str],
                  locations: list[str], log: Callable,
                  warnings: list) -> tuple[list[dict], int]:
    """Matching jobs across boards as ``[{token, job_id, title, company,
    location, url}]`` (interleaved), plus the total number of jobs listed."""
    groups: list[list[dict]] = []
    total = 0
    for ref in boards:
        parsed = parse_board_ref(ref)
        if parsed is None:
            warnings.append(f"'{ref}': not a Greenhouse board token or URL")
            log(f"⚠ '{ref}': not a Greenhouse board token or URL — skipped")
            continue
        token, only_id = parsed
        try:
            resp = board_response(client.get(f"{_API}/{token}/jobs"), "Greenhouse board")
            jobs = resp.json().get("jobs") or []
        except BoardMissing as exc:
            warnings.append(f"{token}: {exc}")
            log(f"⚠ {token}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{token}: could not list jobs ({exc})")
            log(f"⚠ {token}: could not list jobs ({exc})")
            continue
        total += len(jobs)
        picked = []
        for j in jobs:
            jid = str(j.get("id") or "")
            if not jid or (only_id and jid != only_id):
                continue
            # A pasted job URL is an explicit pick — don't let filters drop it.
            if not only_id and not match_job(j, keywords, locations):
                continue
            picked.append({
                "token": token,
                "job_id": jid,
                "title": (j.get("title") or "").strip()[:200] or jid,
                "company": (j.get("company_name") or token).strip()[:120],
                "location": ((j.get("location") or {}).get("name") or "").strip()[:160],
                "url": _HOSTED_JOB.format(token=token, job_id=jid),
            })
        log(f"{token}: {len(picked)} matching of {len(jobs)} open job(s)")
        groups.append(picked)
    return interleave(groups), total


def fetch_questions(client, token: str, job_id: str) -> dict:
    resp = client.get(f"{_API}/{token}/jobs/{job_id}", params={"questions": "true"})
    resp.raise_for_status()
    return resp.json()
