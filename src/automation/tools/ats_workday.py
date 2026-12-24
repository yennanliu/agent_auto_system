"""Workday adapter: discovery, and apply with a stored candidate account.

Workday is the largest pool of employer job boards (about 1,300 distinct
boards in the SimplifyJobs listings alone), and its job list is public:

    POST https://<tenant>.<wdN>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs
    {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "..."}

→ ``{"total": N, "jobPostings": [{title, externalPath, locationsText, …}]}``.
An unknown site answers 404, an unknown tenant 422, a closed board 410 and a
disabled one 403; only 429 means throttling. Pages hold at most 20,
so instead of listing a big board (Northrop Grumman has 3,000+ jobs) the run's
keywords are sent as ``searchText``.

Workday throttles hard and across tenants: quick requests to *different*
companies get HTTP 429, with no Retry-After header. Requests are paced and a
429 backs off (5 s, 10 s, 20 s, 40 s) before giving up with the HTTP error, so
the board scanner can pause too.

Applying (``apply_live``) needs a candidate account at each employer: Workday
has no guest apply. The password per tenant comes from ``password_for``: env
``WORKDAY_PASSWORD_<TENANT>_<WDN>``, the encrypted settings store, the local
accounts file (``data/workday_accounts.json``) or the macOS Keychain. With no
password, the job is listed under ``manual``, unless the run opted in to
``create_accounts``. Then a strong, unique password is generated and saved to
the local accounts file **before** the account is created, so the credentials
are never lost. That file is under ``data/`` (git-ignored) with mode 0600, and
must never be committed.

The questions only exist after sign-in, so planning happens in the browser,
one wizard step at a time (``plans_in_browser``): read each visible
``formField-*`` (label, kind, options), answer it with the shared rules
(``answer_question``), Save and Continue. A required question with no
confident answer stops the job (``skipped`` + ``unanswered``); Workday keeps
the draft, and the next run resumes it with "Continue Application". A dry run
stops at Review. Behaviours learned on a live tenant (3M):

* the sign-in cookie lasts only for the browser session, so sign in every run;
* with a draft, the job page shows ``continueButton``; re-opening
  ``/apply/applyManually`` while signed in gives "Something went wrong";
* field ids drift after the country changes, so every control is found inside
  its own ``formField-*`` box, never by id;
* each step first renders blank: wait for an enabled footer button + fields;
* the résumé is uploaded only when the step has no attachment yet; with
  ``tailor_resume`` on it is the version tailored to this job, as a PDF
  (see ``attach_resume``).
"""
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from src.automation.tools.ats_apply_tool import Adapter, entry_for, tick
from src.automation.tools.ats_common import (
    _MONTHS,
    Question,
    answer_question,
    clean_company_name,
    company_source_option,
    degree_option,
    match_option,
    noop,
    rule_answer,
    split_list,
    standard_for_label,
    standard_value,
    url_path_has,
    visible_text,
    with_job_location,
)
from src.automation.tools.ats_router import BoardRef
from src.automation.tools.resume_tailor import tailored_name, tailored_pdf, tailored_text

PAGE = 20                  # Workday's maximum page size
MAX_PAGES_LISTING = 10     # no search terms: the first 200 jobs
MAX_PAGES_PER_TERM = 5     # per search term: up to 100 jobs
# Search terms per board: the run's keywords with role shorthand expanded
# ("swe" → "software engineer", …), one alternative per keyword per round so
# every keyword is searched before any gets a second alternative.
MAX_TERMS = 5
PACE_S = 1.0               # between page requests
BACKOFF_S = (5, 10, 20, 40)


def split_token(token: str) -> tuple[str, str, str]:
    """``"ngc.wd1/Site"`` → ``("ngc", "wd1", "Site")``."""
    host, _, site = token.partition("/")
    tenant, _, wd = host.rpartition(".")
    if not (tenant and wd and site):
        raise ValueError(f"not a Workday board token: {token!r} (want <tenant>.<wdN>/<site>)")
    return tenant, wd, site


def search_terms(keywords) -> list[str]:
    """Workday search terms for the run's keywords. The runner's title filter
    expands role shorthand (ROLE_ALIASES), so the server-side search must too —
    Workday would answer "swe" with nothing, and a "Software Engineer" posting
    would never reach the filter. Keywords are taken round-robin over their
    alternatives, deduped, capped at MAX_TERMS."""
    from src.automation.tools.ats_common import expand_keywords
    per_kw = [expand_keywords([k.strip()]) for k in keywords if k and k.strip()]
    terms: list[str] = []
    for i in range(max((len(p) for p in per_kw), default=0)):
        for phrases in per_kw:
            if i < len(phrases) and phrases[i].lower() not in (t.lower() for t in terms):
                terms.append(phrases[i])
    return terms[:MAX_TERMS]


class WorkdayAdapter(Adapter):
    platform = "workday"
    label = "Workday"
    plans_in_browser = True  # questions only exist after sign-in
    job_scoped = True  # a job ref searches its requisition id, not the board

    # Opt-in per run (run_ats_apply(create_workday_accounts=True)): create the
    # candidate account at an employer with no stored password.
    create_accounts = False

    def configure(self, *, create_accounts: bool = False, **_options) -> None:
        self.create_accounts = create_accounts

    def __init__(self, sleep=time.sleep):
        self._sleep = sleep
        self._passwords: dict[tuple[str, str], str | None] = {}  # one lookup per tenant per run

    def password(self, host: str, email: str) -> str | None:
        key = (host, email.lower())
        if key not in self._passwords:
            self._passwords[key] = password_for(host, email)
        return self._passwords[key]

    def _post(self, client, url: str, body: dict) -> dict:
        for wait in (*BACKOFF_S, None):
            resp = client.post(url, json=body)
            # Workday throttles with 429 only. 404 (unknown site), 422 (unknown
            # tenant), 410 (closed board) and 403 (a disabled / locked site)
            # are this board's answer, not a rate limit — never wait on them.
            if resp.status_code in (403, 404, 410, 422):
                raise RuntimeError(f"no such Workday site (HTTP {resp.status_code})")
            if resp.status_code == 429 and wait is not None:
                self._sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        raise AssertionError("unreachable")

    def discover(self, client, ref: BoardRef, search: tuple[str, ...] = ()) -> list[dict]:
        tenant, wd, site = split_token(ref.company)
        api = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
        base = f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"
        if ref.job_id:
            # One job: search its requisition id ("…_R10225937-1" → "R10225937-1").
            # "…_R1004419-1": some boards (Capital One) only find "R1004419".
            req = ref.job_id.rsplit("_", 1)[-1]
            terms, max_pages = list(dict.fromkeys([req, re.sub(r"-\d+$", "", req)])), 1
        elif search:
            terms, max_pages = search_terms(search), MAX_PAGES_PER_TERM
        else:
            terms, max_pages = [""], MAX_PAGES_LISTING
        jobs: dict[str, dict] = {}
        first = True
        for term in terms:
            if ref.job_id and ref.job_id in jobs:
                break  # the job link's posting is found: no fallback search
            for page in range(max_pages):
                if not first:
                    self._sleep(PACE_S)
                first = False
                data = self._post(client, api, {"appliedFacets": {}, "limit": PAGE,
                                                "offset": page * PAGE, "searchText": term})
                postings = data.get("jobPostings") or []
                for p in postings:
                    path = (p.get("externalPath") or "").rstrip("/")
                    jid = path.rsplit("/", 1)[-1]
                    if not jid or jid in jobs:
                        continue
                    url = base + path
                    jobs[jid] = {
                        "platform": self.platform, "token": ref.company, "job_id": jid,
                        "title": (p.get("title") or "").strip()[:200] or jid,
                        "company": tenant, "location": (p.get("locationsText") or "").strip()[:160],
                        "url": url, "apply_url": url,
                    }
                if len(postings) < PAGE or (page + 1) * PAGE >= int(data.get("total") or 0):
                    break
        return list(jobs.values())

    # ── apply (in the browser) ───────────────────────────────────────────────

    def manual_reason_for(self, job: dict, profile: dict | None = None) -> str | None:
        """None when this job can be applied to; else why it's listed as manual."""
        host = host_of(job["token"])
        email = (profile or {}).get("email", "")
        if self.password(host, email) or (self.create_accounts and email):
            return None
        return (f"no Workday account stored for {host}. Create one at apply_url with "
                f"{email or 'your e-mail'}, then store its password "
                f"({env_name(host)} or scripts/workday_password.py set {host})")

    def apply_live(self, page, job: dict, profile: dict, answer_fn, dry_run: bool,
                   log: Callable = noop) -> dict:
        """Sign in, open (or resume) the application, answer each step, and stop
        at Review (dry run) or submit. See the module docstring."""
        jid = self.ledger_key(job)
        entry = entry_for(job, [])
        host, email = host_of(job["token"]), profile.get("email", "")
        password = self.password(host, email)
        apply_url = job["url"].rstrip("/") + "/apply/applyManually"
        profile = with_job_location(profile, job_country(job.get("location") or "", job.get("url") or ""),
                                    job.get("company"))
        wiz = Wizard(page, log)
        if not password and self.create_accounts and email:
            created = self._create_account(wiz, apply_url, host, email, log)
            if created is not True:
                entry.update(submitted=False, **created)
                return entry
        elif not password:
            entry.update(status="manual", submitted=False, reason=self.manual_reason_for(job, profile))
            return entry
        elif not wiz.sign_in(apply_url, email, password):
            errors = wiz.errors()
            if any(re.search(r"verify your account", e, re.I) for e in errors):
                # Yahoo: the account exists but its e-mail isn't confirmed yet.
                mark_account(host, email, "needs_verification")
                entry.update(status="account_unverified", submitted=False,
                             reason=f"the Workday account at {host} isn't verified yet: click the link "
                                    f"Workday e-mailed to {email} (check spam); the next run signs in")
                return entry
            entry.update(status="failed", submitted=False,
                         reason=f"could not sign in to Workday at {host}: "
                                + (" | ".join(errors) or "check the stored password"))
            return entry
        opened = wiz.open_application(job["url"])
        if opened == "no_apply":
            entry.update(status="skipped", submitted=False,
                         reason="no Apply / Continue button on the job page (already applied, or closed)")
            return entry
        if opened != "wizard":
            entry.update(status="failed", submitted=False, reason="the application wizard didn't load")
            return entry
        if wiz.employer:
            # "Have you ever worked at Applied Materials…?" on tenant "amat".
            profile = with_job_location(profile, None, job.get("company"), aliases=(wiz.employer,))
        resume_step = False
        for _ in range(MAX_STEPS):
            step = wiz.step()
            if "Review" in step:
                if profile.get("tailor_resume") and not resume_step:
                    log(f"⚠ {jid}: the draft resumed after the résumé step: its résumé wasn't checked")
                return wiz.finish(entry, jid, dry_run)
            log(f"{jid}: {step}")
            if "My Experience" in step:
                resume_step = True
                entry.update(attach_resume(wiz, job, profile, log))
            answers, unanswered = wiz.answer_step(profile, answer_fn)
            entry["answers"].extend(answers)
            if unanswered:
                entry.update(status="skipped", submitted=False, unanswered=unanswered,
                             reason="unanswered required question(s): "
                                    + "; ".join(u[:70] for u in unanswered[:3])
                                    + " (the draft is kept on Workday; add them to extra_answers)")
                log(f"↷ {jid}: {len(unanswered)} required question(s) we can't answer — next")
                return entry
            if not wiz.save_and_continue():
                entry.update(status="failed", submitted=False,
                             reason=f"Workday rejected step '{step}': "
                                    + (" | ".join(wiz.errors()) or "no error shown"))
                return entry
        entry.update(status="failed", submitted=False, reason="never reached the Review step")
        return entry

    def _create_account(self, wiz, apply_url: str, host: str, email: str, log: Callable):
        """Create the candidate account; True when signed in, else the entry
        fields to report. The password is saved locally BEFORE the form is
        sent: whatever happens next, the account is never orphaned."""
        password = generate_password()
        save_account(host, email, password)
        self._passwords[(host, email.lower())] = password
        log(f"creating a Workday account at {host} for {email} (saved to {accounts_path()})")
        outcome = wiz.create_account(apply_url, email, password)
        if outcome == "signed_in":
            mark_account(host, email, "active")
            return True
        if outcome == "guest":
            # The tenant takes applications without an account (Adobe): none
            # was created, so no password is kept for it.
            forget_account(host, email)
            self._passwords.pop((host, email.lower()), None)
            log(f"{host} takes applications without an account: applying as a guest")
            return True
        if outcome == "verify":
            mark_account(host, email, "needs_verification")
            # Not "needs_verification": that is an application whose Submit was
            # clicked, which the runner never resends. Nothing was sent here.
            return {"status": "account_unverified",
                    "reason": f"Workday account created at {host}; it asks to verify {email}. "
                              "Click the link in that e-mail; the next run signs in."}
        if outcome == "exists":
            forget_account(host, email)
            self._passwords.pop((host, email.lower()), None)
            return {"status": "failed",
                    "reason": f"an account for {email} already exists at {host}: store its password "
                              f"({env_name(host)} or scripts/workday_password.py set {host})"}
        mark_account(host, email, "create_failed")
        return {"status": "failed", "reason": f"could not create a Workday account at {host}: "
                                              + (" | ".join(wiz.errors()) or "no confirmation")}

    # Not used: plans_in_browser routes Workday through apply_live.
    def load_form(self, client, job):  # pragma: no cover
        raise NotImplementedError("Workday plans in the browser (apply_live)")

    def plan(self, form, job, profile, answer_fn):  # pragma: no cover
        raise NotImplementedError("Workday plans in the browser (apply_live)")

    def apply(self, page, job, answers, dry_run, log):  # pragma: no cover
        raise NotImplementedError("Workday plans in the browser (apply_live)")


def tailored_file(page, job: dict, profile: dict, employer: str, description: str,
                  log: Callable) -> str:
    """The résumé tailored to this job as a PDF (``tailor_resume``), or "" to
    use the original: no job description, a rewrite that failed the fact
    check, or a PDF that couldn't be made. Never raises."""
    if not description:
        log("no job description to tailor the résumé to: using the original")
        return ""
    data = {"id": job["job_id"], "title": job["title"], "content": description,
            "company_name": employer or job.get("company") or ""}
    text = tailored_text(profile, data)
    path = tailored_pdf(text, profile, data, page.context.browser.browser_type) if text else ""
    if text and not path:
        log("⚠ the tailored résumé couldn't be made into a PDF: using the original")
    return path


def attach_resume(wiz: "Wizard", job: dict, profile: dict, log: Callable) -> dict:
    """Put the résumé on the "My Experience" step: the tailored one with
    ``tailor_resume`` on, else the original. Returns the entry fields to report.

    A resumed draft keeps its attachment, with one exception: a file named like
    one of the résumé library's was put there by an earlier run, before this
    job had a tailored version, so the tailored one replaces it. Any other
    file is the candidate's own and is never touched."""
    original = profile.get("resume_path", "")
    if not original:
        return {}
    attached, name = wiz.attachments(), tailored_name(profile)
    if name in attached:
        return {"resume_tailored": True}                 # an earlier run's, for this same job
    tailoring = profile.get("tailor_resume") is not None
    library = {f for f in os.listdir(os.path.dirname(original) or ".")
               if f.lower().endswith((".pdf", ".doc", ".docx", ".txt", ".md"))} \
        if os.path.isdir(os.path.dirname(original) or ".") else set()
    replace = [f for f in attached if f in library] if tailoring else []
    if attached and not replace:
        return {}
    tailored = tailored_file(wiz.page, job, profile, wiz.employer, wiz.description, log) if tailoring else ""
    if attached:
        if not tailored:
            return {"resume_tailored": False}
        for f in replace:
            if not wiz.remove_attachment(f):
                log(f"⚠ could not remove {f} from the draft: keeping it")
                return {"resume_tailored": False}
    if tailored and wiz.upload_resume(tailored):
        return {"resume_tailored": True, "resume_file": tailored}
    wiz.upload_resume(original)
    return {"resume_tailored": False}


def job_country(location: str, url: str = "") -> str:
    """Workday writes locations as ``<Country>-<Region>-<City>`` ("US-Minnesota-
    Maplewood", "Canada-Ontario-London"): the first segment is the country, and
    the city must not add another ("London" is not the UK here). Anything else
    ("2 Locations") is returned as is, so an unknown country stays unknown."""
    from src.automation.tools.ats_common import countries_in
    if re.fullmatch(r"\s*\d+ Locations\s*", location or "", re.I) and "/job/" in url:
        # "2 Locations" (PayPal): the URL's path names the primary one,
        # "…/job/San-Jose-California-United-States-of-America/…".
        primary = url.split("/job/", 1)[1].split("/", 1)[0].replace("-", " ")
        found = countries_in(primary.lower())
        if len(found) == 1:
            return next(iter(found)).title()
    head = re.split(r"[-,]", location, maxsplit=1)[0].strip()
    if head.upper() in ("US", "USA"):
        return "United States"
    return head if countries_in(head) else location


# ── credentials ──────────────────────────────────────────────────────────────

KEYCHAIN_SERVICE = "agent-auto-system workday {host}"


def host_of(token: str) -> str:
    """``"3m.wd1/Search"`` → ``"3m.wd1"`` (one account per tenant)."""
    tenant, wd, _ = split_token(token)
    return f"{tenant}.{wd}".lower()


def env_name(host: str) -> str:
    return "WORKDAY_PASSWORD_" + re.sub(r"[^A-Z0-9]+", "_", host.upper())


# Accounts the automation created (or the user added): e-mail + password per
# tenant. Under data/, which is git-ignored; written 0600. NEVER commit it.
DEFAULT_ACCOUNTS_PATH = "data/workday_accounts.json"


def accounts_path() -> str:
    return os.getenv("WORKDAY_ACCOUNTS_FILE", DEFAULT_ACCOUNTS_PATH)


def load_accounts(path: str | None = None) -> dict:
    """``{host: {email: {"password", "created_at", "status"}}}``."""
    try:
        with open(path or accounts_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_accounts(data: dict, path: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".workday_accounts_", suffix=".json", dir=folder)
    try:
        os.chmod(tmp, 0o600)  # owner only, before a single secret is written
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def save_account(host: str, email: str, password: str, status: str = "creating",
                 path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    data.setdefault(host, {})[email.lower()] = {
        "password": password, "status": status,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds")}
    _write_accounts(data, path)


def mark_account(host: str, email: str, status: str, path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    entry = data.get(host, {}).get(email.lower())
    if entry is not None:
        entry["status"] = status
        _write_accounts(data, path)


def forget_account(host: str, email: str, path: str | None = None) -> None:
    path = path or accounts_path()
    data = load_accounts(path)
    if data.get(host, {}).pop(email.lower(), None) is not None:
        _write_accounts(data, path)


def generate_password(length: int = 20) -> str:
    """Meets Workday's rules (upper, lower, digit, special, 8+), unique per tenant."""
    pools = ("ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789", "!@#$%*-_=+?")
    chars = [secrets.choice(p) for p in pools]
    chars += [secrets.choice("".join(pools)) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def password_for(host: str, email: str = "") -> str | None:
    """A tenant's password: env var, the encrypted settings store, the local
    accounts file, then (macOS) the Keychain under ``KEYCHAIN_SERVICE``."""
    if os.getenv(env_name(host)):
        return os.environ[env_name(host)]
    try:
        from src.settings_store import get_workday_password
        stored = get_workday_password(host)
        if stored:
            return stored
    except Exception:  # noqa: BLE001 — no DB here: try the file / Keychain
        pass
    if email:
        local = load_accounts().get(host, {}).get(email.lower()) or {}
        if local.get("password") and local.get("status") != "create_failed":
            return local["password"]
    if sys.platform == "darwin" and email:
        try:
            out = subprocess.run(["security", "find-generic-password", "-s",
                                  KEYCHAIN_SERVICE.format(host=host), "-a", email, "-w"],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:  # noqa: BLE001
            pass
    return None


# ── answering one field (pure: unit-tested) ──────────────────────────────────

MAX_STEPS = 9
# Workday's own My Information fields the shared rules don't cover.
SYSTEM_DEFAULTS = ((r"phone device type", "Mobile"),)
_TICK_RE = re.compile(r"agree|acknowledge|certify|terms|consent|i have read|read and understand|"
                      r"confirm (the|this) statement|i confirm (that )?the (data|information)", re.I)  # Adobe: its Terms & Conditions box
_PLACEHOLDER = ("", "select one")


_SKILLS_RE = re.compile(r"\bskills?\b", re.I)


def search_hit(texts: list[str], term: str, loose: bool = False) -> int | None:
    """Index of the search result that IS ``term`` ("Physics", never "Applied
    Physics"). ``loose`` also takes an item naming it first ("Python
    (Programming Language)"), for skills. A name followed by its translation
    ("National Example University (國立範例大學)") is the same name; one with
    more after it ("… University of Arts", "… (Berkeley)") is not."""
    want = term.strip().casefold()
    hit = next((i for i, t in enumerate(texts) if t.strip().casefold() == want), None)
    if hit is None and want:
        hit = next((i for i, t in enumerate(texts)
                    if (m := re.fullmatch(rf"{re.escape(want)}\s*[(（]([^()（）]+)[)）]", t.strip().casefold()))
                    and not re.search(r"[a-z]", m.group(1))), None)
    if hit is None and loose and want:
        hit = next((i for i, t in enumerate(texts)
                    if re.match(rf"{re.escape(want)}(\s*[(\-,:]|$)", t.strip().casefold())), None)
    return hit


def source_search_terms(label: str, profile: dict) -> list[str]:
    """What to type into a long "How did you hear?" prompt whose first page
    has no fitting item: the user's own answer for it (extra answers / saved
    defaults), then the usual source order (company site, job board, other)."""
    lbl = label.lower()
    own = [a for kw, a in profile.get("extra_answers") or [] if kw.lower() in lbl]
    terms = own + ["Website", "Career", "LinkedIn", "Job Board", "Other"]
    return list(dict.fromkeys(t.strip() for t in terms if t and t.strip()))


def experience_plan(f: dict, profile: dict) -> dict | None | bool:
    """My Experience's built-in sections, keyed by automation id: the current
    job (from current_company / current_title / current_start), the highest
    degree, and the first spoken language with its level ("<language>
    proficiency" in extra_answers / saved defaults). False when ``f`` isn't
    one of them; None when it is but the profile has no answer."""
    fid, kind = f.get("field") or "", f["kind"]
    options = [o for o in f.get("options") or [] if o.strip().lower() not in _PLACEHOLDER]
    emp, edu = profile.get("employment") or {}, profile.get("education") or {}
    fill = lambda v: {"action": "fill", "value": v} if v else None  # noqa: E731
    if fid == "formField-jobTitle":
        return fill(emp.get("title"))
    if fid == "formField-companyName":
        return fill(emp.get("company"))
    if fid == "formField-currentlyWorkHere":
        # The profile's job is the current one (it has a start, never an end).
        return {"action": "tick", "value": "checked"} if emp.get("start_year") else None
    if fid == "formField-startDate":
        month = _MONTHS.index(emp["start_month"]) + 1 if emp.get("start_month") in _MONTHS else 0
        return {"action": "date", "value": f"{month:02d}/{emp['start_year']}"} \
            if month and emp.get("start_year") else None
    if kind == "date" and re.search(r"today'?s date", f["label"], re.I):
        # "Please enter today's date on your acknowledgement." (PayPal)
        return {"action": "date", "value": datetime.now().strftime("%m/%d/%Y")}
    if fid == "formField-dateSignedOn":
        # The voluntary self-identification form's signing date: today.
        return {"action": "date", "value": datetime.now().strftime("%m/%d/%Y")}
    if fid == "formField-endDate":
        return None  # the current job has none: "I currently work here" hides it
    if fid in ("formField-firstYearAttended", "formField-lastYearAttended"):
        # Education years: "first year attended: 2011" in extra answers / defaults.
        from src.automation.tools.ats_common import rule_answer
        key = "first year attended" if fid.endswith("firstYearAttended") else "last year attended"
        year = rule_answer(key, {"extra_answers": profile.get("extra_answers") or []})
        return {"action": "date", "value": str(year)} \
            if isinstance(year, str) and re.fullmatch(r"(19|20)\d\d", year.strip()) else None
    if kind == "selectinput" and _SKILLS_RE.search(f["label"]):
        # "Type to Add Skills": a search-as-you-type prompt with no items until
        # something is typed. Search the profile's programming languages (true
        # facts from the run form); an already-chosen skill is kept.
        if f.get("value"):
            return {"action": "keep", "value": f["value"]}
        progs = split_list(profile.get("programming_languages") or "")
        return {"action": "search", "value": progs[0], "terms": progs[:3]} if progs else None
    if fid == "formField-fieldOfStudy":
        # A long searchable list: search the profile's discipline, pick only an exact item.
        return {"action": "search", "value": edu["discipline"]} if edu.get("discipline") else None
    if fid == "formField-school" and kind == "selectinput":
        # The school as a searchable list (PwC, NTU): it opens empty ("No
        # Items.") until something is typed.
        if f.get("value"):
            return {"action": "keep", "value": f["value"]}
        return {"action": "search", "value": edu["school"]} if edu.get("school") else None
    if fid == "formField-schoolName":
        return fill(edu.get("school"))
    if fid == "formField-degree" and kind == "listbox":
        pick = degree_option(options, edu.get("degree") or "")
        return {"action": "pick", "value": pick} if pick else None
    lang = (split_list(profile.get("languages") or "") or [""])[0]
    if fid == "formField-language" and kind == "listbox":
        pick = next((o for o in options if lang and o.lower() == lang.lower()), None)
        return {"action": "pick", "value": pick} if pick else None
    if kind == "listbox" and re.fullmatch(r"(overall|proficiency|level)( level| proficiency)?", f["label"].strip().lower()):
        # Every "<language> proficiency" answer in order, the first one this
        # scale offers: "4 - Fluent" where it exists, "3 - Advanced" on a scale
        # topped by "4 - Native" (Trend Micro).
        key = f"{lang} proficiency".lower()
        levels = [a for kw, a in profile.get("extra_answers") or [] if lang and kw.lower() == key]
        pick = next((hit for lv in levels if (hit := match_option(options, lv))), None)
        return {"action": "pick", "value": pick} if pick else None
    return False


def plan_field(f: dict, profile: dict, answer_fn=None) -> dict | None:
    """What to do with one scraped ``formField``: ``{"action": "pick"|"fill"|
    "tick", "value"}``, or None when there's no confident answer. ``f`` is
    ``{label, kind, required, options}`` (see ``FIELDS_JS``)."""
    label, kind, required = f["label"], f["kind"], f["required"]
    options = [o for o in f.get("options") or [] if o.strip().lower() not in _PLACEHOLDER]
    section = experience_plan(f, profile)
    if section is not False:
        return section
    for pat, default in SYSTEM_DEFAULTS:
        # G-Research's guest form makes Phone Device Type a prompt (selectinput).
        if re.search(pat, label, re.I) and kind in ("listbox", "radio", "selectinput") and options:
            pick = match_option(options, default)
            return {"action": "pick", "value": pick} if pick else None
    if kind in ("listbox", "radio", "selectinput"):
        if kind == "selectinput" and not options:
            return None  # a search-as-you-type prompt (skills): nothing to pick
        ans = answer_question(Question(label, label, "select", required, options), profile, answer_fn)
        return {"action": "pick", "value": ans["value"]} if ans else None
    if kind == "checkbox":
        # Only a required acknowledgement / terms box is ticked; nothing else.
        if required and _TICK_RE.search(label + " " + " ".join(options)):
            return {"action": "tick", "value": "checked"}
        # Voluntary self-identification ("Please check one of the boxes
        # below:" for disability): only ever the decline box.
        from src.automation.tools.ats_common import DEMOGRAPHIC_RE, decline_option
        if re.search(r"disabilit|veteran|gender|race|ethnic", " ".join(options), re.I) \
                or DEMOGRAPHIC_RE.search(label):
            pick = decline_option(options)
            return {"action": "ticks", "value": [pick]} if pick else None
        # "Choose all cities you would accept": the boxes an answer names
        # (extra_answers / saved defaults), each matched to its option; nothing
        # when any named one isn't there.
        if len(options) > 1:
            from src.automation.tools.ats_common import rule_answer, to_option
            ans = rule_answer(label, {"extra_answers": profile.get("extra_answers") or []})
            names = split_list(ans) if isinstance(ans, str) else []
            picks = [match_option(options, n) for n in names]
            if picks and all(picks):
                return {"action": "ticks", "value": list(dict.fromkeys(picks))}
            # "Have you ever worked at Adobe in the following capacity:" with
            # "I have not worked for Adobe in the past.": a rule's "No" ticks
            # the box that says so (Adobe, live), and nothing else.
            if rule_answer(label, profile) == "No":
                none = to_option("No", options)
                if none and re.search(r"\b(not|never|none)\b", none, re.I):
                    return {"action": "ticks", "value": [none]}
        return None
    if kind == "text":
        std = standard_for_label(label)
        value = standard_value(std, profile) if std else ""
        if std == "phone" and f.get("phone_code"):
            value = national_number(value, f["phone_code"])
        if not value:
            ans = answer_question(Question(label, label, "text", required, []), profile, answer_fn)
            value = ans["value"] if ans else ""
        return {"action": "fill", "value": str(value)} if value else None
    if kind == "date":
        # "What is your desired start date?" (Darktrace, live 2026-12-23).
        from src.automation.tools.ats_common import date_answer
        value = date_answer(label, profile)
        return {"action": "date", "value": value} if value else None
    return None  # multi-select prompts: left to the user


def national_number(phone: str, phone_code: str) -> str:
    """The number to type next to Workday's Country Phone Code widget, which
    holds the country code itself ("Taiwan (+886)"): a profile phone of
    "+886 963335868" becomes "963335868" (Workday rejects the "+886" as "not a
    valid format"). A phone in another country's code, or with none, is kept
    as typed, minus the formatting."""
    code = re.search(r"\+\s*(\d{1,4})", phone_code or "")
    digits = re.sub(r"\D", "", phone or "")
    if not phone.strip().startswith("+"):
        return phone.strip()
    if code and digits.startswith(code.group(1)):
        return digits[len(code.group(1)):]
    return phone.strip()


# ── the wizard (browser) ─────────────────────────────────────────────────────

FIELDS_JS = r"""() => Array.from(document.querySelectorAll('[data-automation-id^="formField"]'))
  .map((f, index) => ({f, index})).filter(({f}) => f.offsetParent).map(({f, index}) => {
    const lab = f.querySelector('label, legend');
    const label = lab ? lab.innerText.replace(/\s+/g, ' ').replace(/\*\s*$/, '').trim() : '';
    const required = !!(lab && /\*/.test(lab.innerText)) || !!f.querySelector('[aria-required=true],[required]');
    const btn = f.querySelector('button[aria-haspopup=listbox]');
    const radios = Array.from(f.querySelectorAll('input[type=radio]'));
    const checks = Array.from(f.querySelectorAll('input[type=checkbox]'));
    const text = f.querySelector('textarea, input[type=text]:not([data-uxi-widget-type]), input:not([type]), ' +
                                 'input[type=number], input[type=tel], input[type=email]');
    const optLabel = i => { const l = i.id && document.querySelector('label[for="' + CSS.escape(i.id) + '"]');
                            return (l ? l.innerText : (i.closest('label') || {}).innerText || i.value || '').trim(); };
    const chip = f.querySelector('[data-automation-id=promptOption], [data-automation-id=selectedItem]');
    let kind = 'other', value = '', options = [];
    const upload = f.querySelector('input[type=file]');
    if (upload) { kind = 'file'; value = Array.from(f.querySelectorAll('[data-automation-id=file-upload-item]'))
                    .map(e => e.innerText.trim().split('\n')[0]).filter(Boolean).join(', '); }
    else if (f.querySelector('[data-automation-id=dateInputWrapper]')) {
      kind = 'date';
      const m = f.querySelector('[data-automation-id=dateSectionMonth-input]');
      const d = f.querySelector('[data-automation-id=dateSectionDay-input]');
      const y = f.querySelector('[data-automation-id=dateSectionYear-input]');
      // the sections the widget has (a year-only one has just YYYY)
      const parts = [m, d, y].filter(Boolean);
      value = parts.length && parts.every(x => x.value) ? parts.map(x => x.value).join('/') : ''; }
    else if (f.querySelector('input[data-uxi-widget-type=selectinput]')) { kind = 'selectinput'; value = chip ? chip.innerText.trim() : ''; }
    else if (btn) { kind = 'listbox'; value = btn.innerText.trim(); if (value === 'Select One') value = ''; }
    else if (radios.length) { kind = 'radio'; options = radios.map(optLabel);
                              const c = radios.find(r => r.checked); value = c ? optLabel(c) : ''; }
    else if (checks.length) { kind = 'checkbox'; options = checks.map(optLabel);
                              // a choose-all group is answered once any box is ticked
                              value = checks.filter(c => c.checked).map(optLabel).join(', '); }
    else if (text) { kind = 'text'; value = text.value; }
    return {index, field: f.getAttribute('data-automation-id'), label, required, kind, value, options};
  })"""
_BOXES = "[data-automation-id^='formField']"
_NEXT = "[data-automation-id='pageFooterNextButton']"
_SUBMIT = "[data-automation-id='pageFooterSubmitButton']"
_ERRORS = ("[data-automation-id='errorMessage'], [data-automation-id='inputErrorMessage'], "
           "[data-automation-id='inputAlert'], [role='alert']")
SUCCESS_TEXTS = ("Application Submitted", "application has been submitted",
                 "Thanks for applying", "Thank you for applying", "successfully submitted")


# The job page's schema.org JobPosting names the employer: "0027 Applied
# Materials Taiwan, Ltd" where the tenant id is "amat".
EMPLOYER_JS = r"""() => { for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
  try { const d = JSON.parse(s.textContent); if (d.hiringOrganization) return d.hiringOrganization.name || ''; }
  catch (e) {} } return ''; }"""


_EMAIL_GATE = "[data-automation-id='SignInWithEmailButton']"
_PHONE_CODE_ITEM = re.compile(r"\(\+\d{1,4}\)\s*$")
# Filled fields of these kinds are re-planned on every pass (stale drafts);
# a prompt (selectinput) or upload with a value is left as it is.
RECHECK_KINDS = frozenset({"listbox", "radio", "text", "checkbox", "date"})


def next_field(fields: list[dict], tried: set) -> dict | None:
    """The next field to plan: any empty one, of any kind (a "How did you
    hear?" prompt is a selectinput), or a filled one of a re-checked kind."""
    return next((f for f in fields if (f["label"], f["kind"]) not in tried
                 and (not f["value"] or f["kind"] in RECHECK_KINDS)), None)


def _same(plan: dict, f: dict) -> bool:
    """The field already holds the planned answer."""
    have = (f.get("value") or "").strip()
    if plan["action"] == "ticks":
        return have == ", ".join(plan["value"])
    if plan["action"] == "tick":
        return bool(have)
    if plan["action"] == "date":
        want = [p.lstrip("0") for p in plan["value"].split("/")]
        return [p.lstrip("0") for p in have.split("/")] == want
    want = str(plan["value"]).strip()
    if re.fullmatch(r"[\d\s()+-]{6,}", want) and re.fullmatch(r"[\d\s()+-]{6,}", have):
        # A phone Workday re-formats on save ("963335868" → "0963 335 868").
        return re.sub(r"\D", "", have).lstrip("0") == re.sub(r"\D", "", want).lstrip("0")
    return have.casefold() == want.casefold()  # "Self-Employed" as re-cased by Workday


class Wizard:
    """Drives one tenant's apply wizard on a Playwright page."""

    employer = ""  # from the job page (open_application); "" when it names none

    def __init__(self, page, log: Callable = noop):
        self.page, self.log = page, log
        self.email = ""

    def _wait(self, test, seconds: float) -> bool:
        for _ in range(int(seconds * 2)):
            try:
                if test():
                    return True
            except Exception:  # noqa: BLE001 — page mid-navigation
                pass
            self.page.wait_for_timeout(500)
        return False

    def signed_in(self) -> bool:
        """The header's account menu shows the e-mail. (The menu button exists
        signed out too, so its presence alone proves nothing.)"""
        menu = self.page.locator("[data-automation-id='utilityMenuButton']")
        try:
            return bool(self.email) and any(self.email.lower() in t.lower() for t in menu.all_inner_texts())
        except Exception:  # noqa: BLE001
            return False

    def on_wizard(self) -> bool:
        """The apply wizard is open without signing in (Adobe lets a guest
        apply): a real step, not the "Create Account/Sign In" one."""
        p = self.page
        step = self.step() if p.locator("[data-automation-id='progressBarActiveStep']").count() else ""
        return bool(step) and not re.search(r"sign in|account", step, re.I) \
            and not p.locator("input[data-automation-id='password']").count() \
            and p.locator(_BOXES).count() > 0

    def sign_in(self, url: str, email: str, password: str) -> bool:
        p = self.page
        self.email = email
        p.goto(url, wait_until="domcontentloaded", timeout=45000)
        pw_box = "input[data-automation-id='password']"
        if not self._wait(lambda: p.locator(pw_box).count() or self.signed_in()
                          or p.locator(_EMAIL_GATE).count() or self.on_wizard(), 25):
            return False
        if self.signed_in() or self.on_wizard():
            return True
        self._open_email_form()
        if not self._wait(lambda: p.locator(pw_box).count(), 10):
            return False
        if p.locator("input[data-automation-id='verifyPassword']").count():
            # The create-account form: switch to Sign In (accounts are never created here).
            # A click before the form has settled is lost: retry until it switches.
            for _ in range(4):
                p.locator("[data-automation-id='signInLink']").first.click()
                if self._wait(lambda: not p.locator("input[data-automation-id='verifyPassword']").count(), 4):
                    break
        # The Sign In form re-renders as it mounts: values typed too early are
        # dropped from its state and an EMPTY form is submitted. Let it settle,
        # type like a user (focus, keys, blur), and check the values held.
        self._wait(lambda: p.locator("[data-automation-id='signInSubmitButton']").count(), 10)
        p.wait_for_timeout(1500)
        for sel, value in (("input[data-automation-id='email']", email), (pw_box, password)):
            box = p.locator(sel).first
            box.click()
            box.fill(value)
            box.press("Tab")
        p.wait_for_timeout(500)
        if p.locator("input[data-automation-id='email']").first.input_value() != email:
            return False
        # Workday covers the button with a transparent ``click_filter`` div
        # that takes the click; Enter in the password box is the fallback.
        for attempt in (self._click_sign_in, lambda: p.locator(pw_box).first.press("Enter")):
            try:
                attempt()
            except Exception:  # noqa: BLE001
                continue
            if self._wait(self.signed_in, 12):
                return True
        return False

    def create_account(self, url: str, email: str, password: str) -> str:
        """Fill Workday's Create Account form. Returns "signed_in", "verify"
        (Workday wants the e-mail confirmed first), "exists" or "failed"."""
        p = self.page
        self.email = email
        p.goto(url, wait_until="domcontentloaded", timeout=45000)
        create = "[data-automation-id='createAccountSubmitButton']"
        if not self._wait(lambda: p.locator(create).count() or self.signed_in()
                          or p.locator(_EMAIL_GATE).count() or self.on_wizard(), 25):
            return "failed"
        if self.signed_in():
            return "signed_in"
        if self.on_wizard():
            return "guest"  # no account needed here
        if self._open_email_form():
            # The e-mail form opens on Sign In: switch to Create Account.
            link = p.locator("[data-automation-id='createAccountLink']").first
            if self._wait(lambda: link.count(), 8):
                link.click()
            if not self._wait(lambda: p.locator(create).count(), 10):
                return "failed"
        p.wait_for_timeout(1500)  # the form re-mounts as it settles, like Sign In
        for sel, value in (("input[data-automation-id='email']", email),
                           ("input[data-automation-id='password']", password),
                           ("input[data-automation-id='verifyPassword']", password)):
            box = p.locator(sel).first
            box.click()
            box.fill(value)
            box.press("Tab")
        # The account form's own consent box (terms / privacy) when it has one.
        boxes = p.locator("input[type=checkbox][data-automation-id*='createAccountCheckbox']")
        for i in range(boxes.count()):
            if not boxes.nth(i).is_checked():
                tick(boxes.nth(i))
        p.wait_for_timeout(500)
        overlay = p.locator("[data-automation-id='click_filter'][aria-label='Create Account']")
        (overlay.first.click() if overlay.count() else p.locator(create).first.click(force=True))
        verify = re.compile(r"verify your (account|e-?mail)|verification (e-?mail|link)|check your (e-?mail|inbox)", re.I)
        exists = re.compile(r"already (exists|in use|registered|been used)", re.I)
        for _ in range(40):
            p.wait_for_timeout(500)
            if self.signed_in():
                return "signed_in"
            try:
                body = p.locator("body").inner_text()
            except Exception:  # noqa: BLE001
                continue
            if exists.search(body):
                return "exists"
            if verify.search(body):
                return "verify"
            back_to_sign_in = (p.locator("[data-automation-id='signInSubmitButton']").filter(visible=True).count()
                               and not p.locator("input[data-automation-id='verifyPassword']").count())
            if p.locator(_EMAIL_GATE).filter(visible=True).count() or back_to_sign_in:
                # Yahoo: the new account lands back on the sign-in choices;
                # Salesforce: on the plain Sign In form.
                if self.sign_in(url, email, password):
                    return "signed_in"
                errors = " ".join(self.errors())
                if re.search(r"verify your account", errors, re.I):
                    return "verify"
                if re.search(r"wrong email|password|locked", errors, re.I):
                    # NVIDIA: an e-mail that already had an account lands on
                    # the same choices; the new password then doesn't sign in.
                    return "exists"
                return "failed"
        return "failed"

    def _open_email_form(self) -> bool:
        """Yahoo's tenant first offers Apple / Google / LinkedIn sign-in and
        hides the e-mail form behind "Sign in with email": open it."""
        p = self.page
        gate = p.locator(_EMAIL_GATE).filter(visible=True)
        if not gate.count():
            return False
        # Like Sign In, a click before the page settles is lost: retry until
        # the e-mail form replaces the gate.
        for _ in range(4):
            p.wait_for_timeout(1500)
            try:
                gate.first.click(timeout=5000)
            except Exception:  # noqa: BLE001 — gone already
                pass
            if self._wait(lambda: p.locator("input[data-automation-id='email']").count(), 5):
                break
        return True

    def _click_sign_in(self) -> None:
        p = self.page
        overlay = p.locator("[data-automation-id='click_filter'][aria-label='Sign In']")
        if overlay.count():
            overlay.first.click()
        else:
            p.locator("[data-automation-id='signInSubmitButton']").first.click(force=True)

    def open_application(self, job_url: str) -> str:
        """"wizard" (on a fully rendered step), "no_apply" or "timeout"."""
        p = self.page
        p.goto(job_url, wait_until="domcontentloaded", timeout=45000)
        sel = "[data-automation-id='continueButton'], [data-automation-id='adventureButton']"
        if not self._wait(lambda: p.locator(sel).count(), 20):
            return "no_apply"
        try:
            self.employer = clean_company_name(p.evaluate(EMPLOYER_JS) or "")
        except Exception:  # noqa: BLE001 — optional: the tenant id still applies
            self.employer = ""
        # Read here, not from the posting's JSON API: that one is throttled
        # across tenants (429 even after a 35 s back-off, live 2026-12-23).
        body = p.locator("[data-automation-id='jobPostingDescription']").first
        self._wait(lambda: body.count(), 5)
        self.description = body.inner_html() if body.count() else ""
        # "Apply" renders first; with a saved draft it turns into "Continue
        # Application" a moment later. Clicking Apply → Apply Manually on a job
        # with a draft gives Workday's "Something went wrong".
        cont = p.locator("[data-automation-id='continueButton']").first
        self._wait(lambda: cont.count(), 6)
        if cont.count():
            self.log("resuming the saved draft (Continue Application)")
            cont.click()
        else:
            p.locator("[data-automation-id='adventureButton']").first.click()
            manual = p.locator("[data-automation-id='applyManually']").first
            if not self._wait(lambda: manual.count(), 10):
                return "timeout"
            manual.click()
        return "wizard" if self.wait_for_step() else "timeout"

    def step(self) -> str:
        bar = self.page.locator("[data-automation-id='progressBarActiveStep']")
        return bar.first.inner_text().replace("\n", " ") if bar.count() else ""

    def wait_for_step(self, seconds: float = 40) -> bool:
        """A wizard step fully rendered: an enabled footer button and visible
        fields (Review has none). Each step first renders blank."""
        p = self.page

        def ready():
            btn = p.locator(f"{_NEXT}, {_SUBMIT}").first
            fields = p.locator(f"{_BOXES} >> visible=true").count()
            return btn.count() and btn.is_enabled() and (fields or "Review" in self.step())
        ok = self._wait(ready, seconds)
        if ok:
            p.wait_for_timeout(1200)
        return ok

    def errors(self) -> list[str]:
        try:
            texts = self.page.locator(_ERRORS).all_inner_texts()
        except Exception:  # noqa: BLE001
            return []
        return [t.strip()[:160] for t in texts if t.strip()][:6]

    def fields(self) -> list[dict]:
        return self.page.evaluate(FIELDS_JS)

    def attachments(self) -> list[str]:
        """Names of the files already on this step (a resumed draft)."""
        items = self.page.locator("[data-automation-id='file-upload-item']")
        names = self.page.locator("[data-automation-id='file-upload-item-name']")
        found = [t.strip() for t in names.all_inner_texts()]
        return found or ["?"] * items.count()

    def remove_attachment(self, name: str) -> bool:
        names = self.attachments()
        try:
            item = self.page.locator("[data-automation-id='file-upload-item']").nth(names.index(name))
            item.locator("[data-automation-id='delete-file']").first.click(timeout=5000)
        except Exception:  # noqa: BLE001
            return False
        return self._wait(lambda: name not in self.attachments(), 15)

    def upload_resume(self, path: str) -> bool:
        """True when Workday shows this file as uploaded."""
        p = self.page
        up = p.locator("input[type=file]").first
        if not path or not up.count():
            return False
        up.set_input_files(path)
        name = os.path.basename(path)
        done = self._wait(lambda: name in self.attachments() and p.locator(
            "[data-automation-id='file-upload-successful']").count(), 30)
        self.log(f"résumé uploaded ({name})" if done else f"⚠ no upload confirmation for {name}")
        return done

    def _listbox_options(self, btn):
        """Open a listbox button; its options, scoped by ``aria-controls`` (the
        phone-code widget keeps a stray role=option in the page)."""
        p = self.page
        # A menu left open by the previous field (the "How Did You Hear"
        # prompt) would take the click, so this listbox would never open and
        # the page's stray options would be read as its own (Gamania, live:
        # Country stayed "Japan", read as ['Linkedin', 'Japan (+81)']). Close
        # it first; with nothing open, Escape does nothing.
        p.keyboard.press("Escape")
        p.wait_for_timeout(300)
        btn.click(timeout=8000)
        p.wait_for_timeout(900)
        lb = btn.get_attribute("aria-controls", timeout=5000)
        opts = p.locator(f"[id={json.dumps(lb)}] [role='option']") if lb else \
            p.locator("[role='listbox'] >> visible=true").locator("[role='option']")
        return [t.strip() for t in opts.all_inner_texts()], opts

    def _act(self, f: dict, profile: dict, answer_fn) -> dict | None:
        """Plan one field and put the answer in, unless it's already there."""
        box = self.page.locator(_BOXES).nth(f["index"])
        if f["kind"] == "listbox":
            btn = box.locator("button[aria-haspopup=listbox]").first
            texts, opts = self._listbox_options(btn)
            plan = plan_field({**f, "options": texts}, profile, answer_fn)
            if not plan or plan["value"] == f["value"]:
                self.page.keyboard.press("Escape")
                return plan
            if f["value"]:
                self.log(f"correcting '{f['label'][:60]}': {f['value']} → {plan['value']}")
            opts.nth(texts.index(plan["value"])).click()
            self.page.wait_for_timeout(1200)  # dependent fields (state, phone code) re-render
            return plan
        if f["kind"] == "selectinput":
            search = experience_plan(f, profile)
            if search and search["action"] == "keep":
                return search
            if search and search["action"] == "search":
                if "terms" in search:  # skills: one is enough, add each that is found
                    got = [hit for term in search["terms"]
                           if (hit := self._search_prompt(box, f, term, loose=True))]
                    return {"action": "pick", "value": ", ".join(g["value"] for g in got)} if got else None
                return self._search_prompt(box, f, search["value"])
            return self._prompt(box, f, profile, answer_fn)
        plan = plan_field(f, profile, answer_fn)
        if not plan or _same(plan, f):
            return plan
        if f["value"]:
            self.log(f"correcting '{f['label'][:60]}': {f['value']} → {plan['value']}")
        if f["kind"] == "radio":
            tick(box.locator("input[type=radio]").nth(f["options"].index(plan["value"])))
        elif f["kind"] == "checkbox":
            boxes = box.locator("input[type=checkbox]")
            want = ({f["options"].index(v) for v in plan["value"]} if plan["action"] == "ticks"
                    else set(range(boxes.count())))
            for i in range(boxes.count()):
                if (i in want) != boxes.nth(i).is_checked():
                    tick(boxes.nth(i))  # tick the wanted, untick a stale one
        elif plan["action"] == "date":
            # Workday's MM / YYYY spinbuttons sit under their "MM" / "YYYY"
            # displays (the inputs themselves take no clicks): click a display,
            # type that section.
            parts = plan["value"].split("/")
            names = {3: ("Month", "Day", "Year"), 2: ("Month", "Year"), 1: ("Year",)}[len(parts)]
            for part, text in zip(names, parts, strict=True):
                inp = box.locator(f"[data-automation-id=dateSection{part}-input]")
                if inp.input_value() != text.lstrip("0") and inp.input_value() != text:
                    # Focus the spinbutton itself (a year-only widget's display
                    # takes no clicks), then type that section.
                    inp.focus()
                    self.page.keyboard.type(text, delay=80)
            # Leave the widget so it commits (a year-only one keeps nothing otherwise).
            self.page.keyboard.press("Tab")
            self.page.wait_for_timeout(500)
        elif f["kind"] == "text":
            box.locator("textarea, input:not([type=hidden]):not([type=file])").first.fill(plan["value"])
        return plan

    def _prompt_options(self):
        """The open prompt menu's items. The phone-code prompt keeps its own
        items in the page ("Taiwan (+886)"): never this menu's."""
        items = self.page.locator("[data-automation-id=menuItem]").filter(visible=True) \
            .filter(has_not_text=_PHONE_CODE_ITEM)
        return [t.strip() for t in items.all_inner_texts()], items

    def _prompt(self, box, f: dict, profile: dict, answer_fn) -> dict | None:
        """A Workday prompt ("How Did You Hear About Us?"): open it, pick the
        answer among its items; a category may open a second level, answered
        the same way. Nothing confident: the menu is closed untouched."""
        p = self.page
        inp = box.locator("input[data-uxi-widget-type=selectinput]").first
        inp.click()
        p.wait_for_timeout(1200)
        if rule_answer(f["label"], profile) == "__source__":
            found = self._find_company_source(box, inp, profile)
            if found:
                return found
        picked = []
        for _ in range(2):
            texts, items = self._prompt_options()
            plan = plan_field({**f, "kind": "selectinput", "options": texts}, profile, answer_fn)
            if not plan or plan["value"] not in texts:
                self.log(f"'{f['label'][:40]}': no confident item among {texts[:12]}")
                break
            items.nth(texts.index(plan["value"])).click()
            picked.append(plan["value"])
            chip = box.locator("[data-automation-id=selectedItem]")
            # Wait for the pick to land or the next level to replace the
            # list (Trend Micro: a slow second level was read as the first).
            self._wait(lambda: chip.count() or self._prompt_options()[0] not in (texts, []), 6)
            p.wait_for_timeout(400)
            if chip.count():
                p.keyboard.press("Escape")
                return {"action": "pick", "value": " > ".join(picked)}
        if rule_answer(f["label"], {**profile, "extra_answers": []}) == "__source__":
            # (Asked without extra answers: "how did you hear: LinkedIn" would
            # answer the label itself and hide that it IS the source question.)
            # Nothing landed: the fitting item is further down, or inside another
            # category than the one picked (G-Research: "Third-party boards" held
            # only Glassdoor / Hired.com / Indeed / Kaggle). Search instead.
            p.keyboard.press("Escape")
            p.wait_for_timeout(400)
            inp.click()
            p.wait_for_timeout(800)
            found = self._search_source(box, inp, f, profile, answer_fn)
            if found:
                return found
        self.log(f"'{f['label'][:40]}': picked {' > '.join(picked) or 'nothing'}, but no selection showed")
        p.keyboard.press("Escape")
        return None

    def _close_menu(self, inp) -> None:
        """Close a searched prompt for good. Its result list otherwise stays in
        the page, and the next listbox without ``aria-controls`` (G-Research's
        Phone Device Type) reads those items as its own options."""
        p = self.page
        for _ in range(3):
            p.keyboard.press("Escape")
            if self._wait(lambda: not self._prompt_options()[0]
                          and not p.locator("[role='listbox'] >> visible=true").count(), 2):
                return
            inp.evaluate("el => el.blur()")
        p.wait_for_timeout(300)

    def _search_source(self, box, inp, f: dict, profile: dict, answer_fn) -> dict | None:
        """A long "How did you hear?" list (G-Research, RELX: Glassdoor, Hired,
        Indeed, … with the fitting item far below): type each likely source and
        pick among the matches with the same rules as a short list."""
        p = self.page
        chip = box.locator("[data-automation-id=selectedItem]")
        for term in source_search_terms(f["label"], profile):
            inp.fill("")
            inp.press_sequentially(term, delay=60)
            p.keyboard.press("Enter")
            p.wait_for_timeout(1500)
            texts, items = self._prompt_options()
            if not texts:
                self.log(f"'{f['label'][:40]}': searched {term!r}, no items")
                continue
            plan = plan_field({**f, "kind": "selectinput", "options": texts}, profile, answer_fn)
            if not plan or plan["value"] not in texts:
                self.log(f"'{f['label'][:40]}': searched {term!r}, nothing fitting among {texts[:8]}")
                continue
            items.nth(texts.index(plan["value"])).click()
            if self._wait(lambda: chip.count(), 6):
                self._close_menu(inp)
                self.log(f"'{f['label'][:40]}': searched {term!r} → {plan['value']}")
                return {"action": "pick", "value": plan["value"]}
            p.keyboard.press("Escape")  # a category opened instead: not this one
            p.wait_for_timeout(400)
            inp.click()
            p.wait_for_timeout(800)
        return None

    def _find_company_source(self, box, inp, profile: dict) -> dict | None:
        """"How did you hear?": the company's own site or career site, on the
        first level or inside any category ("Direct Source Candidates" >
        "PayPal Career site", PayPal). None leaves the usual order to pick."""
        p = self.page
        chip = box.locator("[data-automation-id=selectedItem]")
        top, items = self._prompt_options()
        hit = company_source_option(top, profile)
        if hit:
            items.nth(top.index(hit)).click()
            self._wait(lambda: chip.count() or self._prompt_options()[0] not in (top, []), 6)
            if chip.count():
                p.keyboard.press("Escape")
                return {"action": "pick", "value": hit}
            sub, sub_items = self._prompt_options()   # the site opened a level of its own
            inner = company_source_option(sub, profile) or (sub[0] if len(sub) == 1 else None)
            if inner:
                sub_items.nth(sub.index(inner)).click()
                if self._wait(lambda: chip.count(), 6):
                    p.keyboard.press("Escape")
                    return {"action": "pick", "value": f"{hit} > {inner}"}
            return None
        for cat in top:
            p.keyboard.press("Escape")
            p.wait_for_timeout(400)
            inp.click()
            self._wait(lambda: self._prompt_options()[0] == top, 6)
            texts, items = self._prompt_options()
            if cat not in texts:
                continue
            items.nth(texts.index(cat)).click()
            self._wait(lambda: chip.count() or self._prompt_options()[0] not in (top, []), 6)
            if chip.count():
                # A leaf, not a category: undo is not possible, so only a
                # company-site leaf would have been clicked (handled above).
                continue
            sub, sub_items = self._prompt_options()
            hit = company_source_option(sub, profile)
            if hit:
                sub_items.nth(sub.index(hit)).click()
                if self._wait(lambda: chip.count(), 6):
                    p.keyboard.press("Escape")
                    return {"action": "pick", "value": f"{cat} > {hit}"}
        # Back to the first level for the usual order.
        p.keyboard.press("Escape")
        p.wait_for_timeout(400)
        inp.click()
        self._wait(lambda: self._prompt_options()[0] == top, 6)
        return None

    def _search_prompt(self, box, f: dict, term: str, loose: bool = False) -> dict | None:
        """A searchable prompt (Field of Study): type the term, pick the item
        that IS it ("Physics", never "Applied Physics"); ``loose`` (skills)
        also takes "Python (Programming Language)"."""
        p = self.page
        inp = box.locator("input[data-uxi-widget-type=selectinput]").first
        inp.click()
        p.wait_for_timeout(1200)  # the menu opens first; typing before it is lost
        inp.fill("")  # an earlier search's text stays in the box (skills: one term after another)
        inp.press_sequentially(term, delay=60)
        p.keyboard.press("Enter")
        self._wait(lambda: search_hit(self._prompt_options()[0], term, loose) is not None, 6)
        texts, items = self._prompt_options()
        hit = search_hit(texts, term, loose)
        if hit is None:
            self.log(f"'{f['label'][:40]}': no item named {term!r} among {texts[:8]}")
            p.keyboard.press("Escape")
            return None
        items.nth(hit).click()
        p.wait_for_timeout(800)
        self._close_menu(inp)
        return {"action": "pick", "value": texts[hit]}

    def answer_step(self, profile: dict, answer_fn=None) -> tuple[list[dict], list[str]]:
        """Answer every field of the current step. A choice (the country)
        re-renders the step, adding fields and shifting positions, so the
        fields are re-read after every action; each label is tried once.

        A resumed draft keeps what an earlier run chose, possibly from an
        older profile ("no sponsorship needed") or rule: a filled field is
        re-planned and corrected when the answer differs, and on a questions
        step a filled required field with no confident answer now is
        reported, not trusted. Returns (answers, labels still needing one)."""
        answers: list[dict] = []
        stale: list[str] = []
        tried: set[tuple[str, str]] = set()
        questions = "Question" in self.step()
        for _ in range(80):
            todo = next_field(self.fields(), tried)
            if todo is None:
                break
            tried.add((todo["label"], todo["kind"]))
            if todo["field"] == "formField-phoneNumber":
                todo["phone_code"] = next((f["value"] for f in self.fields()
                                           if f["field"] == "formField-countryPhoneCode"), "")
            try:
                plan = self._act(todo, profile, answer_fn)
            except PlaywrightTimeout:
                # The step re-rendered under us (a control vanished): skip this
                # field; a required one still empty is reported below.
                self.log(f"'{todo['label'][:50]}': the control went away mid-step; skipped")
                self.page.keyboard.press("Escape")
                plan = None
            if plan:
                answers.append({"label": todo["label"][:80], "value": plan["value"]})
            elif todo["value"] and todo["required"] and questions:
                stale.append(todo["label"])
        # A later field can re-render the step and clear an earlier answer
        # (Intel's Self Identify: committing the Date unticks the disability
        # box a moment later). Settle, then put back what was cleared, once.
        answered = {a["label"] for a in answers}
        self.page.wait_for_timeout(1500)
        for f in self.fields():
            if f["required"] and not f["value"] and f["label"][:80] in answered:
                self.log(f"re-answering '{f['label'][:60]}' (cleared by the form)")
                self._act(f, profile, answer_fn)
                self.page.wait_for_timeout(800)
        unanswered = [f["label"] for f in self.fields() if f["required"] and not f["value"]]
        return answers, unanswered + [s for s in stale if s not in unanswered]

    def save_and_continue(self) -> bool:
        before = self.step()
        self.page.locator(_NEXT).first.click()
        if not self._wait(lambda: self.step() != before, 20):
            return False
        return self.wait_for_step(30)

    def finish(self, entry: dict, jid: str, dry_run: bool) -> dict:
        """On Review: stop (dry run), or submit and wait for Workday's confirmation."""
        p = self.page
        if dry_run:
            entry.update(status="prepared", submitted=False, reason="dry_run (stopped at Review)")
            self.log(f"✓ {jid}: application prepared up to Review (dry-run, NOT sent)")
            return entry
        # On Review the footer's Submit is usually the same pageFooterNextButton
        # as "Save and Continue", relabelled (3M); some tenants use
        # pageFooterSubmitButton. Click the one that SAYS Submit, never another.
        submit = p.locator(f"{_SUBMIT}, {_NEXT}").filter(has_text=re.compile(r"^\s*Submit\s*$"))
        if not submit.count():
            entry.update(status="failed", submitted=False, reason="no Submit button on the Review step")
            return entry
        submit.first.click()
        if self._wait(lambda: url_path_has(p.url or "", ("userHome",))
                      or visible_text(p, SUCCESS_TEXTS), 30):
            entry.update(status="submitted", submitted=True, confirmation="Workday confirmation shown")
            self.log(f"✓ {jid}: submitted AND confirmed")
            return entry
        errs = self.errors()
        entry.update(status="unconfirmed", submitted=False,
                     reason=("form rejected: " + " | ".join(errs)) if errs
                     else "clicked Submit but no confirmation")
        self.log(f"⚠ {jid}: submit unconfirmed — NOT counting as applied")
        return entry
