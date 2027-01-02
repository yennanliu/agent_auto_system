"""Seek's Quick Apply wizard without a browser: reading a wizard page (HTML → step and
questions) and walking the steps over a driver. Pure; unit-tested with a fake driver.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from src.jobapply.tools.ats_common import (
    Question,
    noop,
)

LOGIN_SCRIPT = "uv run python scripts/seek_login.py"


# ── wizard page reading (pure; HTML → step / questions) ──────────────────────

# URL path suffixes after /job/<id>/apply, most specific first. UNVERIFIED
# against a logged-in session (see module docstring) — the heading table below
# is the fallback when a path is not recognised.
_STEP_PATHS = (
    ("success", ("/apply/success", "/apply/confirmation", "/apply/submitted")),
    ("review", ("/apply/review",)),
    ("questions", ("/apply/role-requirements", "/apply/questions", "/apply/employer-questions")),
    ("profile", ("/apply/profile", "/apply/update-profile")),
    ("documents", ("/apply/documents", "/apply")),
)


_STEP_HEADINGS = (
    ("success", re.compile(r"application (has been |was )?(sent|submitted)|you.?ve applied", re.I)),
    ("review", re.compile(r"review (and|&) submit|review your application", re.I)),
    ("questions", re.compile(r"answer employer questions|employer questions", re.I)),
    ("profile", re.compile(r"update (your )?(seek|jobstreet) profile|update your profile", re.I)),
    ("documents", re.compile(r"choose documents|choose your documents", re.I)),
)


_LOGIN_HOSTS = ("login.seek.com", "login.jobstreet.com", "auth.seek.com")


_LOGIN_PATHS = ("/oauth/login", "/sign-in", "/signin", "/login")


_CHALLENGE_MARKERS = ("Just a moment", "Verify you are human", "Checking your browser")


_ALREADY_APPLIED = re.compile(r"you(?: have|'ve|’ve)? already applied|you applied (on|for this)", re.I)


_CLOSED = re.compile(r"no longer (advertised|available|accepting)|this job (has )?expired|"
                     r"job (ad )?(is )?no longer", re.I)


_ERROR_SELECTORS = ("[aria-invalid='true']", "[role='alert']", "[data-automation*='error']")


def _page_text(soup) -> str:
    return " ".join(soup.get_text(" ").split())


def _headings(soup) -> str:
    return " | ".join(" ".join(h.get_text(" ").split()) for h in soup.find_all(["h1", "h2", "h3"]))


def classify_step(url: str, html: str) -> str:
    """Which wizard step a page is: ``documents`` · ``questions`` · ``profile``
    · ``review`` · ``success`` — or ``login`` (session expired), ``challenge``
    (bot check), ``already_applied``, ``closed``, ``unknown``."""
    soup = BeautifulSoup(html or "", "html.parser")
    title = (soup.title.get_text() if soup.title else "") or ""
    text = _page_text(soup)
    if any(m in title or m in text[:600] for m in _CHALLENGE_MARKERS):
        return "challenge"
    u = urlparse(url or "")
    host, path = (u.netloc or "").lower(), (u.path or "").rstrip("/").lower()
    if any(h in host for h in _LOGIN_HOSTS) or any(path.endswith(p) or f"{p}/" in path for p in _LOGIN_PATHS):
        return "login"
    heads = _headings(soup)
    if _ALREADY_APPLIED.search(heads) or _ALREADY_APPLIED.search(text[:2000]):
        return "already_applied"
    for step, suffixes in _STEP_PATHS:
        if any(path.endswith(s) for s in suffixes) and "/apply" in path:
            return step
    for step, pat in _STEP_HEADINGS:
        if pat.search(heads):
            return step
    if _CLOSED.search(text[:3000]):
        return "closed"
    return "unknown"


def form_errors(html: str) -> list[str]:
    """Visible validation messages on a wizard page (best-effort)."""
    soup = BeautifulSoup(html or "", "html.parser")
    out: list[str] = []
    for el in soup.select("[role='alert'], [data-automation*='error'], .error, [id$='-message']"):
        t = " ".join(el.get_text(" ").split())
        if t and t not in out and len(t) < 300:
            out.append(t)
    return out[:5]


_STAR = re.compile(r"\s*[*✱]\s*$|\s*\((required|optional)\)\s*$", re.I)


def _clean_label(text: str) -> str:
    t = " ".join((text or "").split())
    for _ in range(2):
        t = _STAR.sub("", t)
    return t.strip()


def _label_text(soup, el) -> str:
    ids = (el.get("aria-labelledby") or "").split()
    if ids:
        parts = [soup.find(id=i) for i in ids]
        txt = " ".join(p.get_text(" ") for p in parts if p is not None)
        if txt.strip():
            return txt
    if el.get("id"):
        lab = soup.find("label", attrs={"for": el["id"]})
        if lab is not None:
            return lab.get_text(" ")
    parent = el.find_parent("label")
    if parent is not None:
        return parent.get_text(" ")
    return el.get("aria-label") or el.get("placeholder") or ""


def _group_label(soup, inputs) -> str:
    """The question text of a radio / checkbox group: its fieldset legend, or
    the label of the element named by the group's aria-labelledby."""
    first = inputs[0]
    group = first.find_parent(attrs={"role": re.compile("radiogroup|group")})
    if group is not None and group.get("aria-labelledby"):
        txt = " ".join(t.get_text(" ") for i in group["aria-labelledby"].split()
                       if (t := soup.find(id=i)) is not None)
        if txt.strip():
            return txt
    fs = first.find_parent("fieldset")
    if fs is not None and fs.find("legend") is not None:
        return fs.find("legend").get_text(" ")
    if group is not None and group.get("aria-label"):
        return group["aria-label"]
    return ""


def _optional(text: str) -> bool:
    return bool(re.search(r"\(optional\)", text or "", re.I))


def _required(el, label_raw: str, default: bool) -> bool:
    if el.has_attr("required") or (el.get("aria-required") or "").lower() == "true":
        return True
    if re.search(r"[*✱]\s*$|\(required\)", label_raw or "", re.I):
        return True
    return default and not _optional(label_raw)


def read_questions(html: str, required_default: bool = True) -> list[Question]:
    """The employer questions on a wizard page, as shared ``Question``s.

    ``key`` encodes how to fill it: ``"<control>|<attr>=<value>"`` where control
    is select / radio / checkbox / text and attr is ``id`` or ``name``. A field
    with no required marker counts as required unless it says "(optional)"
    (``required_default``): Seek's employer questions are compulsory, and a
    false "required" only ever skips a job, never sends a guess."""
    soup = BeautifulSoup(html or "", "html.parser")
    scope = max(soup.find_all("form"), key=lambda f: len(f.find_all(["input", "select", "textarea"])),
                default=None) or soup
    out: list[Question] = []
    seen_groups: set[str] = set()
    for el in scope.find_all(["select", "input", "textarea"]):
        tag = el.name
        typ = (el.get("type") or "text").lower() if tag == "input" else tag
        if typ in ("hidden", "submit", "button", "file", "search", "image", "reset"):
            continue
        if el.has_attr("disabled"):
            continue
        if typ in ("radio", "checkbox"):
            name = el.get("name") or el.get("id") or ""
            if not name or name in seen_groups:
                continue
            seen_groups.add(name)
            inputs = [i for i in scope.find_all("input", attrs={"type": typ}) if (i.get("name") or i.get("id")) == name]
            options = [_clean_label(_label_text(soup, i)) or (i.get("value") or "") for i in inputs]
            raw = _group_label(soup, inputs)
            if not raw and len(inputs) == 1:
                raw = _label_text(soup, inputs[0])  # a lone "I agree…" box
            attr = "name" if el.get("name") else "id"
            kind = "multiselect" if typ == "checkbox" and len(inputs) > 1 else "select"
            req = any(_required(i, raw, required_default and typ == "radio") for i in inputs) or \
                (typ == "checkbox" and len(inputs) > 1 and required_default and not _optional(raw))
            out.append(Question(f"{typ}|{attr}={name}", _clean_label(raw), kind, req,
                                [o for o in options if o]))
            continue
        ident = ("id", el["id"]) if el.get("id") else ("name", el.get("name") or "")
        if not ident[1]:
            continue
        raw = _label_text(soup, el)
        if tag == "select":
            opts = [" ".join(o.get_text(" ").split()) for o in el.find_all("option")
                    if (o.get("value") or "").strip() and not o.has_attr("disabled")]
            opts = [o for o in opts if o and not re.match(r"^(select|choose|please select)\b", o, re.I)]
            out.append(Question(f"select|{ident[0]}={ident[1]}", _clean_label(raw), "select",
                                _required(el, raw, required_default), opts))
        else:
            out.append(Question(f"text|{ident[0]}={ident[1]}", _clean_label(raw), "text",
                                _required(el, raw, required_default)))
    return out


# ── the wizard walker (pure logic over a driver; unit-tested with a fake) ────

_MAX_STEPS = 10


STOP_STATUSES = ("session_expired", "blocked")  # every later job would fail the same way


class SessionError(RuntimeError):
    """The browser / saved session could not be opened: no job can be applied."""


def walk_wizard(driver, job: dict, plan_fn: Callable[[list[Question]], tuple[list[dict], list[str]]],
                *, cover_letter: str = "", resume_name: str = "", dry_run: bool = True,
                on_submit: Callable[[], bool] | None = None, log: Callable = noop,
                resume_file: Callable[[], str] | None = None) -> dict:
    """Walk one Quick Apply wizard. ``driver`` does the browser work
    (``open``, ``snapshot``, ``choose_documents``, ``fill``, ``click``,
    ``wait_success``); this function decides. Returns a result entry whose
    ``status`` is prepared · submitted · unconfirmed · skipped · failed ·
    session_expired · blocked. ``on_submit`` is called immediately before the
    Submit click (the ledger marks the job "pending"); False → not sent.
    ``resume_file()`` makes this job's tailored résumé ("" = none); it is uploaded at
    the documents step, except in a dry run (Seek keeps uploads)."""
    entry = {k: job.get(k, "") for k in ("job_id", "url", "title", "company", "location")}
    driver.open(job)
    last = None
    repeats = 0
    for _ in range(_MAX_STEPS):
        url, html = driver.snapshot()
        step = classify_step(url, html)
        log(f"  · step: {step}")
        key = (step, (url or "").split("?")[0])
        repeats = repeats + 1 if key == last else 0
        last = key
        if step == "login":
            return {**entry, "status": "session_expired", "submitted": False,
                    "reason": f"Seek asked to sign in — the saved session expired; re-run `{LOGIN_SCRIPT}`"}
        if step == "challenge":
            return {**entry, "status": "blocked", "submitted": False,
                    "reason": "Seek answered with its bot check (Cloudflare) instead of the form"}
        if step == "already_applied":
            return {**entry, "status": "skipped", "submitted": False, "reason": "already applied (Seek)"}
        if step == "closed":
            return {**entry, "status": "skipped", "submitted": False, "reason": "job no longer advertised"}
        if step == "unknown":
            heads = _headings(BeautifulSoup(html or "", "html.parser"))[:120]
            return {**entry, "status": "skipped", "submitted": False, "unknown_step": True,
                    "reason": f"unrecognised Quick Apply page ({urlparse(url or '').path or url!r}, "
                              f"headings: {heads or 'none'}) — layout changed? skipped, nothing sent"}
        if repeats >= 2:
            errs = form_errors(html)
            return {**entry, "status": "skipped", "submitted": False,
                    "reason": f"stuck on the '{step}' step"
                              + (f" — the form says: {'; '.join(errs)}" if errs else "")}
        if step == "success":
            # Reached without our Submit: the wizard's success page is only
            # ever shown after a submission (ours or an earlier one).
            return {**entry, "status": "skipped", "submitted": False,
                    "reason": "Seek shows this job as already applied (success page)"}
        if step == "documents":
            for note in driver.choose_documents(resume_name=resume_name,
                                                cover_letter=_personalise(cover_letter, job)) or []:
                log(f"  · {note}")
            if resume_file is not None and "resume_tailored" not in entry:
                path = resume_file()
                sent = bool(path) and (dry_run or driver.upload_resume(path))
                entry.update(resume_tailored=sent, **({"resume_file": path} if sent else {}))
                log("  · tailored résumé: " + ("made, not uploaded (dry run)" if sent and dry_run
                                               else "uploaded" if sent else "not used — a saved one is sent"))
            if repeats == 1 and form_errors(html):
                return {**entry, "status": "skipped", "submitted": False,
                        "reason": "documents step rejected: " + "; ".join(form_errors(html))}
            driver.click("continue")
            continue
        if step == "questions":
            questions = read_questions(html)
            answers, unanswered = plan_fn(questions)
            if unanswered:
                return {**entry, "status": "skipped", "submitted": False, "unanswered": unanswered,
                        "reason": "unanswered required question(s): "
                                  + "; ".join(u[:70] for u in unanswered[:3])}
            if repeats == 1:
                errs = form_errors(html)
                if errs:
                    return {**entry, "status": "skipped", "submitted": False,
                            "reason": "the employer form rejected our answers: " + "; ".join(errs)}
            driver.fill(answers)
            entry["answers"] = [{"label": a["label"], "value": a["value"]} for a in answers]
            driver.click("continue")
            continue
        if step == "profile":
            driver.click("continue")  # never edit the user's Seek profile
            continue
        if step == "review":
            if dry_run:
                return {**entry, "status": "prepared", "submitted": False, "reason": "dry_run"}
            if on_submit is not None and on_submit() is False:
                return {**entry, "status": "skipped", "submitted": False,
                        "reason": "claim lost to another run before Submit — not sent"}
            if not driver.click("submit"):
                return {**entry, "status": "failed", "submitted": False,
                        "reason": "no Submit button on the review page"}
            if driver.wait_success():
                return {**entry, "status": "submitted", "submitted": True,
                        "confirmation": "Seek showed its application-sent page"}
            return {**entry, "status": "unconfirmed", "submitted": False,
                    "reason": "clicked Submit but never saw Seek's success page"}
    return {**entry, "status": "failed", "submitted": False,
            "reason": f"did not reach review within {_MAX_STEPS} steps"}


def _personalise(text: str, job: dict) -> str:
    """``{company}`` / ``{title}`` in the cover letter → this job's."""
    out = (text or "").strip()
    for k in ("company", "title"):
        out = out.replace("{" + k + "}", job.get(k) or "")
    return out
