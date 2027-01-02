"""Ashby adapter (jobs.ashbyhq.com).

  * Discover: public Job Board API
    ``api.ashbyhq.com/posting-api/job-board/<jobs page name>``.
  * Form: the hosted page's own public GraphQL query (``ApiJobPosting``) returns
    every field with its type, required flag and options, so the form is planned
    without a browser. Survey forms ride along: their REQUIRED fields (the GDPR
    "Data Consent" acknowledgement EU employers add) are answered; optional EEO
    surveys are left blank.
  * Apply: each field lives in ``.ashby-application-form-field-entry
    [data-field-path=<path>]`` (checkbox groups in a ``fieldset`` labelled for the
    path). Yes/No questions are ``button[data-option=yes|no]``; location is a
    combobox; dates are a react-datepicker text box (MM/DD/YYYY).
"""
import re

from src.jobapply.core.board import board_response
from src.jobapply.tools.ats_apply_tool import (
    Adapter,
    entry_for,
    open_form,
    pick_autocomplete,
    submit_and_confirm,
    tick,
)
from src.jobapply.tools.ats_common import (
    Question,
    answer_question,
    bare_number,
    call_answer_fn,
    date_answer,
    home_country,
    location_parts,
    match_option,
    rule_answer,
    standard_for_label,
    standard_value,
    with_job_location,
)
from src.jobapply.tools.ats_router import BoardRef

_BOARD_API = "https://api.ashbyhq.com/posting-api/job-board"
_GRAPHQL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
_JOBS = "https://jobs.ashbyhq.com"
_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {"
    " jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName,"
    " jobPostingId: $jobPostingId) { id title locationName"
    " applicationForm { sections { fieldEntries { field isRequired } } }"
    " surveyForms { sections { fieldEntries { field isRequired } } } } }"
)

SUBMIT_SELECTORS = ["button.ashby-application-form-submit-button",
                    "button:has-text('Submit Application')", "button:has-text('Submit application')"]
SUCCESS_TEXTS = ("Thank you for applying", "Your application was successfully submitted",
                 "Application submitted", "application has been submitted")
# The box Ashby shows only after the application was accepted. Its text is the
# company's own when they set one, so the texts above miss it.
SUCCESS_SELECTOR = ".ashby-application-form-success-container"
VERIFY_TEXTS = ("verification code", "verify your email")
ERROR_SELECTOR = ".ashby-application-form-errors, [class*='_error_'], [role='alert']"

_TEXT_TYPES = {"String", "Email", "Phone", "LongText", "Number", "Url", "SocialLink"}


class AshbyAdapter(Adapter):
    platform = "ashby"
    label = "Ashby"

    def __init__(self):
        self._descriptions: dict[str, str] = {}     # job_id → description, from the listing
        # job_id → (form paths, profile, answer_fn), for questions the page adds later
        self._planned: dict[str, tuple[set[str], dict, object]] = {}

    def description(self, client, job: dict) -> str:
        return self._descriptions.get(job["job_id"], "")

    def discover(self, client, ref: BoardRef, search: tuple[str, ...] = ()) -> list[dict]:
        resp = client.get(f"{_BOARD_API}/{ref.company}", params={"includeCompensation": "false"})
        board_response(resp, "Ashby job board")
        jobs = []
        for j in resp.json().get("jobs") or []:
            jid = str(j.get("id") or "")
            if not jid or j.get("isListed") is False:
                continue
            locs = [j.get("location") or ""] + [
                (s.get("location") if isinstance(s, dict) else str(s)) or ""
                for s in j.get("secondaryLocations") or []]
            where = "; ".join(x for x in locs if x)
            if j.get("isRemote") and "remote" not in where.lower():
                where = f"{where} (Remote)".strip()
            base = f"{_JOBS}/{ref.company}/{jid}"
            self._descriptions[jid.lower()] = j.get("descriptionHtml") or j.get("descriptionPlain") or ""
            jobs.append({
                "platform": self.platform, "token": ref.company, "job_id": jid.lower(),
                "title": (j.get("title") or "").strip()[:200] or jid,
                "company": ref.company, "location": where[:160],
                "url": j.get("jobUrl") or base,
                "apply_url": j.get("applyUrl") or f"{base}/application",
            })
        return jobs

    def load_form(self, client, job: dict) -> list[dict]:
        resp = client.post(_GRAPHQL, json={
            "operationName": "ApiJobPosting",
            "variables": {"organizationHostedJobsPageName": job["token"], "jobPostingId": job["job_id"]},
            "query": _QUERY,
        })
        resp.raise_for_status()
        data = resp.json()
        if data.get("errors"):
            raise RuntimeError(str(data["errors"][0].get("message", "GraphQL error"))[:120])
        posting = (data.get("data") or {}).get("jobPosting")
        if not posting:
            raise RuntimeError("job posting not found (closed?)")
        fields = []
        sections = [(s, False) for s in (posting.get("applicationForm") or {}).get("sections") or []]
        for survey in posting.get("surveyForms") or []:
            sections += [(s, True) for s in (survey or {}).get("sections") or []]
        for section, is_survey in sections:
            for fe in section.get("fieldEntries") or []:
                f = fe.get("field") or {}
                if f.get("isDeactivated") or (is_survey and not fe.get("isRequired")):
                    continue
                fields.append({
                    "path": f.get("path") or "", "label": (f.get("title") or "").strip(),
                    "type": f.get("type") or "", "required": bool(fe.get("isRequired")),
                    "options": [str(v.get("label")) for v in f.get("selectableValues") or []
                                if v.get("label")],
                })
        return fields

    def plan(self, form: list[dict], job: dict, profile: dict, answer_fn):
        self._planned[job.get("job_id", "")] = ({f["path"] for f in form}, profile, answer_fn)
        return self._answers(form, job, profile, answer_fn)

    def _answer_revealed(self, page, job: dict, entry: dict, log, net) -> tuple[list[str], list[str]]:
        """Answer the required questions that appeared because of an earlier answer.

        Ashby's form API doesn't list them: Mapbox asks "Please briefly describe
        your current situation" only after Yes to visa sponsorship, and refused
        the application without it (live 2027-01-02). An answer can reveal
        another question, hence the rounds. Returns ``(unanswered, failed)``."""
        known, profile, answer_fn = self._planned.get(job.get("job_id", ""), (None, {}, None))
        if known is None:
            return [], []
        known = set(known)
        for _ in range(REVEAL_ROUNDS):
            page.wait_for_timeout(500)
            new = [f for f in page.evaluate(_REQUIRED_ON_PAGE) if f["path"] not in known]
            if not new:
                return [], []
            log(f"{len(new)} more required question(s) appeared: " + "; ".join(f["label"][:60] for f in new))
            answers, unanswered = self._answers(new, job, profile, answer_fn)
            if unanswered:
                return unanswered, []
            failed = fill(page, answers, log, net)
            if failed:
                return [], failed
            entry["answers"] += entry_for(job, answers)["answers"]
            known |= {f["path"] for f in new}
        return [], []

    def _answers(self, form: list[dict], job: dict, profile: dict, answer_fn):
        profile = with_job_location(profile, job.get("location"), job.get("company"))
        answers: list[dict] = []
        unanswered: list[str] = []
        for f in form:
            path, label, typ, req, opts = f["path"], f["label"], f["type"], f["required"], f["options"]
            ans = None
            std = {"_systemfield_name": "full_name", "_systemfield_email": "email",
                   "_systemfield_phone": "phone"}.get(path) \
                or {"Email": "email", "Phone": "phone"}.get(typ) \
                or (standard_for_label(label) if typ in _TEXT_TYPES else None)
            if path == "_systemfield_name" and standard_for_label(label) in ("first_name", "last_name"):
                # Relabelled "First name", with a question of its own for the
                # last name (Alan, live 2027-01-02).
                std = standard_for_label(label)
            if path == "_systemfield_resume" or (typ == "File" and re.search(r"resume|\bcv\b", label, re.I)):
                val = standard_value("resume", profile)
                ans = {"field": path, "kind": "file", "value": val, "label": label} if val else None
            elif typ == "File":
                if re.search(r"cover letter", label, re.I) and standard_value("cover_letter_file", profile):
                    ans = {"field": path, "kind": "file",
                           "value": standard_value("cover_letter_file", profile), "label": label}
            elif typ == "Location" or path == "_systemfield_location":
                val = standard_value("location", profile)
                ans = {"field": path, "kind": "location", "value": val, "label": label} if val else None
            elif std:
                val = standard_value(std, profile)
                ans = {"field": path, "kind": "text", "value": val, "label": label} if val else None
            elif path == _DATA_CONSENT:
                ans = _consent_answer(path, label, opts, profile)
            elif typ == "Date":
                ans = _date_answer(path, label, req, profile, answer_fn)
            elif typ == "Boolean":
                ans = answer_question(Question(path, label, "select", req, ["Yes", "No"]), profile, answer_fn)
                if ans:
                    ans["kind"] = "yesno"
            elif typ == "ValueSelect":
                ans = answer_question(Question(path, label, "select", req, opts), profile, answer_fn)
            elif typ == "MultiValueSelect":
                ans = answer_question(Question(path, label, "multiselect", req, opts), profile, answer_fn)
            elif typ in _TEXT_TYPES:
                ans = answer_question(Question(path, label, "text", req, []), profile, answer_fn)
            if typ == "Number" and ans:  # the field refuses "50,000€" (Venn, live 2027-01-02)
                ans["value"] = bare_number(ans["value"], label)
            if ans is not None and ans.get("value") not in (None, "", []):
                answers.append(ans)
            elif req:
                unanswered.append(label or path)
        return answers, unanswered

    def apply(self, page, job: dict, answers: list[dict], dry_run: bool, log) -> dict:
        entry = entry_for(job, answers)
        if not open_form(page, job["apply_url"], ".ashby-application-form-field-entry"):
            entry.update(status="failed", submitted=False,
                         reason="application form did not load (job closed?)")
            return entry
        net = SubmitWatch(page)
        try:
            failed = fill(page, answers, log, net)
            unanswered: list[str] = []
            if not failed:
                unanswered, failed = self._answer_revealed(page, job, entry, log, net)
            if unanswered:
                entry.update(status="skipped", submitted=False, unanswered=unanswered,
                             reason="unanswered required question(s): "
                             + "; ".join(u[:70] for u in unanswered[:3]))
                return entry
            if failed:
                entry.update(status="failed", submitted=False,
                             reason="could not fill: " + "; ".join(f[:60] for f in failed[:3]))
                return entry
            return submit_and_confirm(
                page, job, entry, dry_run=dry_run, label="Ashby",
                submit_selectors=SUBMIT_SELECTORS, success_texts=SUCCESS_TEXTS,
                success_selector=SUCCESS_SELECTOR,
                verify_texts=VERIFY_TEXTS, error_selector=ERROR_SELECTOR, log=log,
                before_click=net.settle, fired=net.fired)
        finally:
            net.close()


REVEAL_ROUNDS = 4
# The required questions on the page, in ``load_form``'s shape. Every question's
# title label names its path in ``for``. A control this can't tell gets a type
# the planner doesn't know, so the job is skipped instead of guessed.
_REQUIRED_ON_PAGE = """() => [...document.querySelectorAll('label.ashby-application-form-question-title[for]')]
  .filter((l) => /(^|\\s)_required_/.test(l.className) && l.getClientRects().length)
  .map((l) => {
    const box = l.closest('.ashby-application-form-field-entry, fieldset');
    if (!box) return { path: l.htmlFor, label: l.innerText.trim(), type: '?', required: true, options: [] };
    const has = (q) => !!box.querySelector(q);
    const type = has("input[type='file']") ? 'File'
      : has('button[data-option]') ? 'Boolean'
      : has("input[type='radio']") ? 'ValueSelect'
      : has("input[type='checkbox']") ? 'MultiValueSelect'
      : has('.ashby-application-form-input-date') ? 'Date'
      : has("[role='combobox']") ? '?'
      : has('textarea') ? 'LongText'
      : has("input[type='email']") ? 'Email'
      : has("input[type='tel']") ? 'Phone'
      : has("input[type='number']") ? 'Number'
      : has("input[type='text'], input[type='url']") ? 'String' : '?';
    const options = /Select$/.test(type)
      ? [...box.querySelectorAll('label')].filter((o) => o !== l).map((o) => o.innerText.trim()).filter(Boolean) : [];
    return { path: l.htmlFor, label: l.innerText.trim(), type, required: true, options };
  })"""

_GRAPHQL_PATH = "/api/non-user-graphql"
# ApiSubmitSingleApplicationFormAction, or ApiSubmitMultipleFormsAction when the
# posting carries survey forms (Data Consent) — both seen in Ashby's bundle.
# Sent last of an upload's three requests (file handle, S3, this one).
_ATTACH_OP = "ApiSetFormValueToFile"
UPLOAD_WAIT_MS = 20000
_SUBMIT_OP = re.compile(r"^ApiSubmit\w*Forms?Action$")


class SubmitWatch:
    """Watches the hosted form's GraphQL traffic.

    Every edit autosaves through ``ApiSetFormValue``; a Submit click made while
    one is still in flight is silently ignored (no request, no message — seen
    live on OpenAI / Notion / Cohere / Modal, Dec 2026). ``settle`` waits for
    the autosaves to finish; ``fired`` says whether the submit mutation was
    actually sent, which lets ``submit_and_confirm`` re-click an ignored click
    without ever sending the application twice. ``attached`` counts the files
    Ashby has accepted."""

    def __init__(self, page):
        self.page = page
        self.pending = 0
        self.submitted = False
        self.attached = 0
        self._handlers = (("request", self._on_request), ("requestfinished", self._on_done),
                          ("requestfailed", self._on_done), ("response", self._on_response))
        for event, fn in self._handlers:
            page.on(event, fn)

    @staticmethod
    def _op(request) -> str:
        url = request.url or ""
        if _GRAPHQL_PATH not in url or request.method != "POST":
            return ""
        m = re.search(r"[?&]op=([A-Za-z]+)", url)
        return m.group(1) if m else "?"

    def _on_request(self, request) -> None:
        op = self._op(request)
        if not op:
            return
        if _SUBMIT_OP.match(op):
            self.submitted = True
        elif op == "ApiSetFormValue":
            self.pending += 1

    def _on_done(self, request) -> None:
        if self._op(request) == "ApiSetFormValue":
            self.pending = max(0, self.pending - 1)

    def _on_response(self, response) -> None:
        if response.ok and self._op(response.request) == _ATTACH_OP:
            self.attached += 1

    def wait_attached(self, before: int) -> bool:
        """True once Ashby accepted a file it had not accepted at ``before``."""
        waited = 0
        while self.attached <= before and waited < UPLOAD_WAIT_MS:
            self.page.wait_for_timeout(250)
            waited += 250
        return self.attached > before

    def fired(self) -> bool:
        return self.submitted

    def settle(self, timeout_ms: int = 15000) -> None:
        """Wait until no autosave is in flight (then a short quiet period)."""
        waited = 0
        while self.pending and waited < timeout_ms:
            self.page.wait_for_timeout(250)
            waited += 250
        self.page.wait_for_timeout(1000)

    def close(self) -> None:
        for event, fn in self._handlers:
            try:
                self.page.remove_listener(event, fn)
            except Exception:  # noqa: BLE001 — page already closed
                pass


_DATA_CONSENT = "_systemfield_data_consent_ack"
_AGREE = re.compile(r"^\s*(i\s+)?(agree|accept|consent|yes)\b", re.I)


def _consent_answer(path, label, options, profile) -> dict | None:
    """Ashby's GDPR "Data Consent" survey (required by EU employers: may the
    company keep the application and contact you about other roles?). An Extra
    Answer for it wins; otherwise agree — the answer an applicant who wants the
    job gives, and the one the form exists to collect."""
    raw = rule_answer(label, profile)
    pick = match_option(options, raw) if isinstance(raw, str) and raw else None
    pick = pick or next((o for o in options if _AGREE.search(o)), None)
    return {"field": path, "kind": "select", "value": pick, "label": label} if pick else None


def _date_answer(path, label, required, profile, answer_fn) -> dict | None:
    """A date question ("When can you start?"): the shared rules, else the LLM."""
    value = date_answer(label, profile)
    if value:
        return {"field": path, "kind": "date", "value": value, "label": label}
    if required and answer_fn is not None:
        txt = call_answer_fn(answer_fn, label, "text", [])
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", txt):
            return {"field": path, "kind": "date", "value": txt, "label": label}
    return None


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _container(page, path: str):
    return page.locator(f".ashby-application-form-field-entry[data-field-path={_q(path)}], "
                        f"fieldset:has(label[for={_q(path)}])").first


def _check_option(scope, text: str) -> None:
    """Tick the checkbox / radio in ``scope`` whose label best matches ``text``."""
    labels = scope.locator("label")
    texts = [t.strip() for t in labels.all_inner_texts()]
    pick = match_option([t for t in texts if t], text)
    if pick is None:
        raise LookupError(f"no option {text!r}")
    label = labels.nth(texts.index(pick))
    target = label.get_attribute("for")
    if target:
        tick(scope.locator(f"[id={_q(target)}]"))
    else:
        label.click(timeout=5000)


def _attach(page, box, path: str, net: SubmitWatch | None, log) -> bool:
    """Upload ``path`` and make sure Ashby has it. The file name shows in the form
    even when the upload fails, and Submit is then rejected with "Missing entry
    for required field: Resume" (a dropped connection, 2026-12-29), so only
    Ashby's own answer counts. One retry."""
    for attempt in range(2):
        before = net.attached if net else 0
        file_input = box.locator("input[type='file']").first
        if attempt:  # choosing the same file again fires no change event
            file_input.set_input_files([], timeout=15000)
        file_input.set_input_files(path, timeout=15000)
        if net is None:
            page.wait_for_timeout(2500)
            return True
        if net.wait_attached(before):
            return True
        log("⚠ Ashby did not accept the file" + ("; uploading it again" if attempt == 0 else ""))
    return False


def fill(page, answers: list[dict], log, net: SubmitWatch | None = None) -> list[str]:
    failed: list[str] = []
    for a in answers:
        path, kind, value, label = a["field"], a["kind"], a["value"], a["label"]
        try:
            box = _container(page, path)
            if box.count() == 0:
                failed.append(label)
                continue
            if kind == "file":
                if not _attach(page, box, value, net, log):
                    failed.append(label)
            elif kind == "yesno":
                box.locator(f"button[data-option={_q(str(value).lower())}]").first.click(timeout=5000)
            elif kind == "location":
                city = (location_parts(value) or [value])[0]
                if not pick_autocomplete(page, box.locator("input").first, city, "[role='option']",
                                         want=value, also=(city,)):
                    # Some boards set the field to countries only, whatever its
                    # label says (SplitMetrics, Block Labs, live 2027-01-02).
                    # ``whole``: never "Taiwan, Eastern Cape, South Africa".
                    country = home_country(value)
                    if not country or not pick_autocomplete(page, box.locator("input").first, country,
                                                            "[role='option']", want=country, whole=True):
                        failed.append(label)
            elif kind == "date":
                el = box.locator("input").first
                el.click(timeout=5000)
                el.fill(str(value))
                el.press("Enter")
                page.keyboard.press("Escape")
            elif kind in ("select", "multiselect"):
                values = value if isinstance(value, list) else [value]
                if box.locator("input[type='checkbox'], input[type='radio']").count():
                    for v in values:
                        _check_option(box, str(v))
                else:  # long option lists render as a combobox
                    combo = box.locator("input").first
                    for v in values:
                        if not pick_autocomplete(page, combo, str(v)[:40], "[role='option']", want=str(v)):
                            raise LookupError(f"no option {v!r}")
            else:
                el = box.locator("input:not([type='file']):not([type='checkbox']), textarea").first
                el.fill(str(value), timeout=5000)
        except Exception as exc:  # noqa: BLE001
            log(f"⚠ could not fill '{label[:60]}' ({type(exc).__name__}: {str(exc)[:80]})")
            failed.append(label)
    return failed
