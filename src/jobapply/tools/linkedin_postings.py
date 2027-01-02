"""LinkedIn per-job posting details — the real employment type and apply method for one
job — and the ``external[]`` rows for jobs that apply off LinkedIn.
"""
import json
import urllib.parse
import urllib.request

from src.jobapply.tools import linkedin_pacing as pacing
from src.jobapply.tools.linkedin_session import _BASE

# ── per-job posting details (the real job-type / apply-method source) ─────────

# The search UI drops f_JT/f_WT, so a job's employment type and apply method
# come from the logged-in posting API instead (the guest jobPosting endpoint no
# longer exposes the apply URL). Fetched with the run's own browser context, so
# it carries the saved session cookies; LinkedIn requires the JSESSIONID value
# echoed back as a csrf-token header.
_POSTING_API = (_BASE + "/voyager/api/jobs/jobPostings/{job_id}"
                "?decorationId=com.linkedin.voyager.deco.jobs.web.shared.WebFullJobPosting-65")


_POSTING_HEADERS = {
    "x-restli-protocol-version": "2.0.0",
    "accept": "application/vnd.linkedin.normalized+json+2.1",
}


# LinkedIn employment-status URN suffixes → ats_common.EMPLOYMENT_TYPES.
_EMPLOYMENT_STATUS = {
    "FULL_TIME": "full_time", "PART_TIME": "part_time", "CONTRACT": "contract",
    "TEMPORARY": "temporary", "INTERNSHIP": "internship",
    "VOLUNTEER": "other", "OTHER": "other",
}


# Requested types as LinkedIn can express them (no LinkedIn "freelance" type).
_WANTED_AS_LINKEDIN = {"freelance": "contract"}


# ATS platforms ats_apply lists for manual apply rather than applying to.
_MANUAL_ATS = frozenset({"workday", "personio", "bamboohr"})


def _walk_json(obj):
    """Every dict nested anywhere in a JSON value (normalized responses spread
    the posting across `data` and `included`)."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def parse_job_posting(data) -> dict:
    """The fields we need from a jobPostings response (dict or JSON text):

    ``{employment_type, employment_label, easy_apply, apply_url, closed,
    location}`` — ``employment_type`` is canonical (``part_time``…) or "" when
    unknown; ``easy_apply`` is True/False, or None when the apply method is
    unknown. Missing pieces stay empty rather than raising."""
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            data = {}
    out = {"employment_type": "", "employment_label": "", "easy_apply": None,
           "apply_url": "", "closed": False, "location": ""}
    for d in _walk_json(data):
        label = d.get("formattedEmploymentStatus")
        if isinstance(label, str) and label and not out["employment_label"]:
            out["employment_label"] = label
        status = d.get("employmentStatus")
        if isinstance(status, str) and status and not out["employment_type"]:
            out["employment_type"] = _EMPLOYMENT_STATUS.get(status.rsplit(":", 1)[-1].upper(), "")
        if d.get("jobState") == "CLOSED":
            out["closed"] = True
        loc = d.get("formattedLocation")
        if isinstance(loc, str) and loc and not out["location"]:
            out["location"] = loc
        typ = str(d.get("$type") or "")
        if typ.endswith("OffsiteApply") or (isinstance(d.get("companyApplyUrl"), str)
                                            and d.get("companyApplyUrl")):
            out["easy_apply"] = False
            url = d.get("companyApplyUrl")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                out["apply_url"] = url
        elif typ.endswith("OnsiteApply") and out["easy_apply"] is None:
            out["easy_apply"] = True
    if not out["employment_type"] and out["employment_label"]:
        from src.jobapply.tools.ats_common import normalize_job_types
        found = normalize_job_types([out["employment_label"]])
        out["employment_type"] = found[0] if found else ""
    return out


def wanted_employment_types(job_types: str | list[str]) -> set[str]:
    """Canonical types a ``job_types`` filter asks for, as LinkedIn labels jobs
    (freelance → contract). Empty set = no filter."""
    from src.jobapply.tools.ats_common import parse_employment_types
    text = ", ".join(job_types) if isinstance(job_types, list) else (job_types or "")
    types, _unknown = parse_employment_types(text)
    return {_WANTED_AS_LINKEDIN.get(t, t) for t in types}


def job_type_skip_reason(posting: dict, wanted: set[str], wanted_label: str) -> str:
    """A skip reason when the posting's employment type is known and not one of
    ``wanted``; "" to keep it (no filter, or the type is unknown — fail open)."""
    if not wanted:
        return ""
    etype = posting.get("employment_type") or ""
    if not etype or etype in wanted:
        return ""
    label = posting.get("employment_label") or etype.replace("_", "-")
    return f"job type {label} not in {wanted_label}"


def parse_description(data) -> str:
    """The job description in a jobPostings response, or ""."""
    try:
        data = json.loads(data) if isinstance(data, (str, bytes)) else data
    except (ValueError, TypeError):
        return ""
    for d in _walk_json(data):
        desc = d.get("description")
        if isinstance(desc, dict) and isinstance(desc.get("text"), str) and desc["text"].strip():
            return desc["text"].strip()
    return ""


def fetch_description(page, job_id: str, log) -> str:
    """The job's description from the posting API: one request, charged to the
    shared budget. "" on a failure; pacing.LinkedInStop passes through."""
    pacing.spend(log, sleep=lambda secs: page.wait_for_timeout(secs * 1000))
    try:
        return parse_description(_posting_json(page, job_id))
    except pacing.LinkedInStop:
        raise
    except Exception as exc:  # noqa: BLE001
        log(f"  · {job_id}: job description unavailable ({type(exc).__name__})")
        return ""


def _fetch_job_posting(page, job_id: str) -> dict:
    """The posting's fields (``parse_job_posting``). Raises on any failure — the
    caller fails open."""
    return parse_job_posting(_posting_json(page, job_id))


def _posting_json(page, job_id: str) -> str:
    """GET the posting JSON through the page's browser context (session cookies)."""
    csrf = ""
    for c in page.context.cookies(_BASE):
        if c.get("name") == "JSESSIONID":
            csrf = str(c.get("value") or "").strip('"')
            break
    if not csrf:
        raise RuntimeError("no JSESSIONID cookie in the session")
    resp = page.request.get(_POSTING_API.format(job_id=urllib.parse.quote(str(job_id))),
                            headers={**_POSTING_HEADERS, "csrf-token": csrf},
                            timeout=15000)
    pacing.stop_if_throttled(resp.status)
    if not resp.ok:
        raise RuntimeError(f"HTTP {resp.status}")
    return resp.text()


def external_entry(job: dict, posting: dict) -> dict:
    """A result row for an external-apply job (``external[]``). Routes the
    employer's apply URL with ats_router.detect_ats; ``ats_supported`` is True
    only for platforms ats_apply actually applies to, and only when the URL names
    one job: a board-only link would let ats_apply pick *any* opening on that
    board, so it stays a manual lead."""
    from src.jobapply.tools.ats_router import detect_ats
    url = posting.get("apply_url") or ""
    ref = detect_ats(url) if url else None
    return {
        "job_id": job.get("job_id", ""),
        "title": job.get("title", ""),
        "company": job.get("company", ""),
        "location": posting.get("location", ""),
        "employment_type": posting.get("employment_label") or posting.get("employment_type", ""),
        "linkedin_url": job.get("url", ""),
        "apply_url": url,
        "ats": ref.platform if ref else "",
        "ats_supported": bool(ref and ref.supported and ref.job_id
                              and ref.platform not in _MANUAL_ATS),
    }


def ats_boards_string(external: list[dict]) -> str:
    """Comma-joined apply URLs of the ``external[]`` rows ats_apply can apply
    to — paste into (or pipe via ``{{steps.N.result.ats_boards}}`` to) an
    ``ats_apply`` step's ``boards``. Commas inside a URL are escaped."""
    out: list[str] = []
    for e in external:
        url = (e.get("apply_url") or "").replace(",", "%2C")
        if e.get("ats_supported") and url and url not in out:
            out.append(url)
    return ",".join(out)
