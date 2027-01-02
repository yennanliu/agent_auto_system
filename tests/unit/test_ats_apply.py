"""Multi-ATS apply (Phase 1): router, platform adapters, shared runner, flow.

Adapter tests run against trimmed REAL responses captured from each platform
(tests/fixtures/ats/): Lever's server-rendered apply form, Ashby's GraphQL form
definition, Workable's form API, and each public job-listing API. No network.
"""
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools.ats_ashby import AshbyAdapter, SubmitWatch
from src.jobapply.tools.ats_common import (
    build_profile,
    date_answer,
    rule_answer,
    standard_for_label,
    standard_value,
    start_date_from_notice,
)
from src.jobapply.tools.ats_greenhouse import GreenhouseAdapter
from src.jobapply.tools.ats_lever import LeverAdapter, parse_form
from src.jobapply.tools.ats_router import BoardRef, detect_ats, parse_board_ref
from src.jobapply.tools.ats_smartrecruiters import SmartRecruitersAdapter
from src.jobapply.tools.ats_workable import WorkableAdapter

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"


def _fixture(name):
    text = (FIX / name).read_text(encoding="utf-8")
    return json.loads(text) if name.endswith(".json") else text


class _Resp:
    def __init__(self, data=None, status=200, text=""):
        self._data, self.status_code, self.text = data, status, text

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    """Routes by URL substring → (data | text). Records every call."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _hit(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for key, val in self.routes.items():
            if key in url:
                if isinstance(val, _Resp):
                    return val
                return _Resp(text=val) if isinstance(val, str) else _Resp(val)
        return _Resp({}, 404)

    def get(self, url, params=None):
        return self._hit("GET", url, params=params)

    def post(self, url, json=None):
        return self._hit("POST", url, json=json)

    def close(self):
        pass


PROFILE = build_profile(
    first_name="Ada", last_name="Lovelace", email="ada@example.com", phone="+1 415 555 0100",
    current_location="San Francisco, CA", authorized_countries="United States",
    linkedin_url="https://linkedin.com/in/ada", github_url="https://github.com/ada",
    notice_period="2 weeks", languages="English, Chinese", school="Stanford University",
    resume_path="/tmp/cv.pdf", extra_answers="office three days: Yes",
)


def _by_label(answers):
    return {a["label"]: a["value"] for a in answers}


# ── router ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ref,expected", [
    ("https://jobs.lever.co/palantir", BoardRef("lever", "palantir")),
    ("jobs.lever.co/Palantir/6ED76CE8-4156-4b60-b120-403538bd66cd/apply",
     BoardRef("lever", "palantir", "6ed76ce8-4156-4b60-b120-403538bd66cd")),
    ("https://jobs.eu.lever.co/acme", BoardRef("lever", "acme", "", "eu")),
    ("https://jobs.ashbyhq.com/Notion", BoardRef("ashby", "Notion")),   # case kept: API is case-sensitive
    ("https://jobs.ashbyhq.com/openai/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3/application",
     BoardRef("ashby", "openai", "8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3")),
    ("https://apply.workable.com/huggingface/", BoardRef("workable", "huggingface")),
    ("https://apply.workable.com/huggingface/j/0bd8c06db3/apply/",
     BoardRef("workable", "huggingface", "0BD8C06DB3")),
    ("https://acme.workable.com/j/ABC123DEF", BoardRef("workable", "acme", "ABC123DEF")),
    ("https://jobs.smartrecruiters.com/Ubisoft2/744000162345149-senior-gameplay-programmer",
     BoardRef("smartrecruiters", "Ubisoft2", "744000162345149")),
    ("https://jobs.smartrecruiters.com/oneclick-ui/company/x/publication/y?dcr_ci=Ubisoft2",
     BoardRef("smartrecruiters", "Ubisoft2")),
    ("https://boards.greenhouse.io/figma/jobs/5426468004", BoardRef("greenhouse", "figma", "5426468004")),
    ("https://acme.wd5.myworkdayjobs.com/en-US/careers", BoardRef("workday", "acme.wd5/careers")),
    ("https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs/job/IRVING-TX/Eng_R-531729",
     BoardRef("workday", "wf.wd1/WellsFargoJobs", "Eng_R-531729")),
    ("workday:ngc.wd1/Northrop_Grumman_External_Site", BoardRef("workday", "ngc.wd1/Northrop_Grumman_External_Site")),
    ("lever:palantir", BoardRef("lever", "palantir")),
    ("greenhouse:figma/123", BoardRef("greenhouse", "figma", "123")),
    ("workable:huggingface", BoardRef("workable", "huggingface")),
    ("smartrecruiters:BoschGroup", BoardRef("smartrecruiters", "BoschGroup")),
])
def test_parse_board_ref(ref, expected):
    assert parse_board_ref(ref) == expected


@pytest.mark.parametrize("ref", ["", "palantir", "https://example.com/jobs/1",
                                 "https://jobs.workable.com/view/abc123/backend-engineer",
                                 "https://apply.workable.com/api/v3/x", "foo:bar"])
def test_parse_board_ref_rejects_ambiguous_or_foreign(ref):
    assert parse_board_ref(ref) is None


def test_bare_token_needs_a_default_platform():
    assert parse_board_ref("palantir", default_platform="lever") == BoardRef("lever", "palantir")


def test_workday_is_a_discovery_platform():
    ref = detect_ats("https://acme.wd1.myworkdayjobs.com/External")
    assert ref == BoardRef("workday", "acme.wd1/External") and ref.supported
    assert parse_board_ref("workday:acme") is None                       # tenant.wdN/site needed


# ── shared core additions ────────────────────────────────────────────────────

def test_start_date_from_notice():
    today = date(2026, 11, 19)
    assert start_date_from_notice("2 weeks", today) == date(2026, 12, 3)
    assert start_date_from_notice("1 month", today) == date(2026, 12, 19)
    assert start_date_from_notice("Immediately", today) == today
    assert start_date_from_notice("", today) is None
    assert start_date_from_notice("negotiable", today) is None


@pytest.mark.parametrize("label,name", [
    ("First name", "first_name"), ("Last Name*", "last_name"), ("Legal Name", "full_name"),
    ("Email address", "email"), ("Phone Number", "phone"), ("Mobile", "phone"),
    # Workday in CJK locales (Micron, Taiwan): the Western-script name is the profile's.
    ("Given Name - Western Script", "first_name"), ("Family Name - Western Script", "last_name"),
    ("Given Name (Local Script)", None), ("Family Name - Local Script", None),
    ("Linkedin", "linkedin"), ("GitHub profile", "github"), ("Portfolio URL", "website"),
    ("Why us?", None), ("Phone interview availability", None),
    ("Share 2-3 of your open-source contributions with links (GitHub PRs)", None),
])
def test_standard_for_label(label, name):
    assert standard_for_label(label) == name


def test_standard_value_and_profile():
    assert standard_value("full_name", PROFILE) == "Ada Lovelace"
    assert standard_value("city", PROFILE) == "San Francisco"
    assert standard_value("website", PROFILE) == "https://github.com/ada"  # falls back to GitHub
    assert standard_value("nope", PROFILE) == ""
    assert build_profile(first_name="a", last_name="b", email="c", years_experience="x")["years"] == 3


def test_new_shared_rules():
    p = {**PROFILE, "education": {"school": "Stanford University", "degree": "BSc"}}
    assert rule_answer("Please tell us how you heard about this opportunity.", p) == "__source__"
    assert rule_answer("Which university are you currently attending?", p) == "Stanford University"
    assert rule_answer("What is your highest level of education?", p) == "BSc"
    # A content question that mentions GitHub is not the profile-URL field.
    assert rule_answer("Share 2-3 open-source contributions with links (GitHub PRs)", p) is None
    assert rule_answer("GitHub profile", p) == "https://github.com/ada"
    # US tech cities resolve the job's country for generic authorization questions.
    sf = {**p, "job_countries": {"united states"}}
    assert rule_answer("Are you authorized to work in the country where the job is located?", sf) == "Yes"


# ── Lever ────────────────────────────────────────────────────────────────────

def test_lever_discover_normalizes_postings():
    client = _Client({"api.lever.co/v0/postings/palantir": _fixture("lever_postings.json")})
    jobs = LeverAdapter().discover(client, BoardRef("lever", "palantir"))
    assert jobs[0]["job_id"] == "0ccbe620-a3ef-41d1-a5c4-68e56b3c91d0"
    assert jobs[0]["apply_url"].endswith("/apply") and jobs[0]["platform"] == "lever"
    assert all(j["title"] and j["location"] is not None for j in jobs)
    assert client.calls[0][2]["params"] == {"mode": "json"}


def test_lever_eu_site_uses_eu_api():
    client = _Client({"api.eu.lever.co": []})
    LeverAdapter().discover(client, BoardRef("lever", "acme", region="eu"))
    assert client.calls[0][1].startswith("https://api.eu.lever.co/")


def test_lever_form_parsing_reads_every_question():
    form = parse_form(_fixture("lever_form.html"))
    by_name = {f["name"]: f for f in form}
    assert by_name["resume"]["control"] == "file" and by_name["resume"]["required"]
    assert by_name["location"]["control"] == "location"
    assert by_name["phone"]["required"] is False
    langs = next(f for f in form if f["label"].startswith("Language Skill"))
    assert langs["control"] == "checkbox" and langs["required"] and "English (ENG)" in langs["options"]
    auth = next(f for f in form if f["label"].startswith("Are you legally authorized"))
    assert auth["control"] == "radio" and auth["options"] == ["Yes", "No"]
    assert all("✱" not in f["label"] for f in form)


def test_lever_plan_answers_everything_and_puts_resume_first():
    form = parse_form(_fixture("lever_form.html"))
    answers, unanswered = LeverAdapter().plan(form, {"location": "Singapore, Singapore"}, PROFILE, None)
    assert unanswered == []
    assert answers[0]["kind"] == "file"                           # resume before text fields
    got = _by_label(answers)
    assert got["Full name"] == "Ada Lovelace"
    assert got["Language Skill(s) (Check all that apply)"] == ["English (ENG)", "Mandarin (MAN)"]
    # A Singapore job for a US-authorized candidate: not authorized, needs sponsorship.
    assert got["Are you legally authorized to work in the country for which you are applying?"] == "No"
    assert any(v == "Yes" for k, v in got.items() if k.startswith("Will you now or in the future"))
    assert got["Are you a Singapore citizen?"] == "No"
    assert next(v for k, v in got.items() if k.startswith("Which university")) == "Stanford University"
    assert "Palantir Website" in got.values()                     # how-did-you-hear → careers site


def test_lever_required_question_without_answer_skips_job():
    form = parse_form(_fixture("lever_form.html"))
    bare = build_profile(first_name="Ada", last_name="L", email="a@b.c", resume_path="/cv.pdf")
    _, unanswered = LeverAdapter().plan(form, {"location": "Singapore"}, bare, None)
    assert "Current location" in unanswered
    assert any(u.startswith("Which university") for u in unanswered)


def test_lever_required_eeo_select_declines():
    html = """<form id="application-form"><li class="application-question">
      <div class="application-label">Gender ✱</div>
      <select name="eeo[gender]" required><option value="">Select</option>
        <option value="Male">Male</option><option value="Female">Female</option>
        <option value="Decline">Decline to self-identify</option></select></li></form>"""
    answers, unanswered = LeverAdapter().plan(parse_form(html), {}, PROFILE, None)
    assert unanswered == [] and answers[0]["value"] == "Decline to self-identify"


# ── Ashby ────────────────────────────────────────────────────────────────────

def test_ashby_discover_skips_unlisted_and_marks_remote():
    board = _fixture("ashby_board.json")
    board["jobs"].append({"id": "hidden", "title": "Secret", "isListed": False})
    board["jobs"].append({"id": "r1", "title": "Remote SWE", "location": "US", "isRemote": True})
    jobs = AshbyAdapter().discover(_Client({"job-board/openai": board}), BoardRef("ashby", "openai"))
    ids = [j["job_id"] for j in jobs]
    assert "hidden" not in ids and "8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3" in ids
    assert next(j for j in jobs if j["job_id"] == "r1")["location"] == "US (Remote)"


def test_ashby_form_and_plan_from_real_graphql():
    client = _Client({"non-user-graphql": _fixture("ashby_form.json")})
    form = AshbyAdapter().load_form(client, {"token": "openai", "job_id": "8fb1615c"})
    assert client.calls[0][2]["json"]["variables"]["organizationHostedJobsPageName"] == "openai"
    answers, unanswered = AshbyAdapter().plan(form, {"location": "San Francisco"}, PROFILE, None)
    assert unanswered == []
    kinds = {a["label"]: (a["kind"], a["value"]) for a in answers}
    assert kinds["Legal Name"] == ("text", "Ada Lovelace")
    assert kinds["Phone Number"] == ("text", "+1 415 555 0100")
    assert kinds["Where are you currently located?"][0] == "location"
    assert kinds["Are you authorized to work in the country where the job is located?"] == ("yesno", "Yes")
    assert kinds["Applicant Arbitration Agreement Acknowledgement"][0] == "multiselect"
    date_kind, date_val = kinds["When can you start a new role?"]
    assert date_kind == "date" and len(date_val.split("/")) == 3


def test_ashby_graphql_error_raises():
    client = _Client({"non-user-graphql": {"errors": [{"message": "Cannot query field"}]}})
    with pytest.raises(RuntimeError, match="Cannot query field"):
        AshbyAdapter().load_form(client, {"token": "x", "job_id": "y"})


def test_ashby_date_from_explicit_extra_answer():
    form = [{"path": "d1", "label": "Earliest start date", "type": "Date", "required": True, "options": []}]
    prof = {**PROFILE, "extra_answers": [("start date", "2027-01-15")]}
    answers, _ = AshbyAdapter().plan(form, {}, prof, None)
    assert answers[0]["value"] == "01/15/2027"


@pytest.mark.parametrize("label,extra,want", [
    ("What is your desired start date?", [("start date", "2027-01-15")], "01/15/2027"),
    ("What is your desired start date?", [("start date", "1/15/2027")], "1/15/2027"),
    ("What is your desired start date?", [("start date", "negotiable")], None),   # unreadable: not guessed
    ("When did you start your current job?", [], None),            # not about the notice period
    ("Date you started at your last employer", [], None),
    ("Visa start date", [], None),
    ("Date of birth", [], None),
])
def test_date_answer(label, extra, want):
    assert date_answer(label, {**PROFILE, "notice_period": "2 weeks", "extra_answers": extra}) == want


def test_date_answer_counts_from_the_notice_period():
    two_weeks = (date.today() + timedelta(days=14)).strftime("%m/%d/%Y")
    month = (date.today() + timedelta(days=30)).strftime("%m/%d/%Y")
    prof = {**PROFILE, "notice_period": "2 weeks", "extra_answers": []}
    assert date_answer("When can you start?", prof) == two_weeks
    assert date_answer("Earliest availability", {**prof, "extra_answers": [("availab", "1 month")]}) == month


def _ashby_field(path, label, typ):
    return {"path": path, "label": label, "type": typ, "required": True, "options": []}


def test_ashby_name_field_relabelled_first_name():
    # Alan: the built-in name field asks for the first name only.
    form = [_ashby_field("_systemfield_name", "First name", "String"), _ashby_field("q", "Last name", "String")]
    assert _by_label(AshbyAdapter().plan(form, {}, PROFILE, None)[0]) == {
        "First name": "Ada", "Last name": "Lovelace"}
    for label in ("Name", "Full Name", "What should we call you?"):
        form = [_ashby_field("_systemfield_name", label, "String")]
        assert AshbyAdapter().plan(form, {}, PROFILE, None)[0][0]["value"] == "Ada Lovelace"


def test_ashby_number_field_gets_digits_or_nothing():
    # Venn: "50,000€" can't be typed into <input type=number>.
    form = [_ashby_field("q", "What are your salary expectations?", "Number")]
    answers, unanswered = AshbyAdapter().plan(form, {}, {**PROFILE, "salary": "50,000€"}, None)
    assert (answers[0]["value"], unanswered) == ("50000", [])
    assert AshbyAdapter().plan(form, {}, {**PROFILE, "salary": "50,000 to 60,000€"}, None) == (
        [], ["What are your salary expectations?"])


def test_ashby_unknown_required_type_is_unanswered():
    form = [{"path": "s1", "label": "Rate yourself", "type": "Score", "required": True, "options": []}]
    assert AshbyAdapter().plan(form, {}, PROFILE, None) == ([], ["Rate yourself"])


def _survey_posting(*entries):
    return {"data": {"jobPosting": {
        "id": "j", "title": "FDE", "locationName": "Paris",
        "applicationForm": {"sections": [{"fieldEntries": [
            {"field": {"path": "_systemfield_name", "title": "Full Name", "type": "String"},
             "isRequired": True}]}]},
        "surveyForms": [{"sections": [{"fieldEntries": list(entries)}]}],
    }}}


_CONSENT = {"field": {"path": "_systemfield_data_consent_ack", "title": "Data Consent",
                      "type": "ValueSelect",
                      "selectableValues": [{"label": "I agree"}, {"label": "No, I do not agree"}]},
            "isRequired": True}
_EEO = {"field": {"path": "g1", "title": "What is your gender identity?", "type": "ValueSelect",
                  "selectableValues": [{"label": "Man"}, {"label": "Woman"}]},
        "isRequired": False}


def test_ashby_required_survey_fields_join_the_form():
    """Dust (Dec 2026): a required "Data Consent" survey rejected every submit
    ("Missing entry for required field: Data Consent"); optional EEO surveys
    stay blank."""
    client = _Client({"non-user-graphql": _survey_posting(_CONSENT, _EEO)})
    form = AshbyAdapter().load_form(client, {"token": "dust", "job_id": "j"})
    assert [f["path"] for f in form] == ["_systemfield_name", "_systemfield_data_consent_ack"]
    assert "surveyForms" in client.calls[0][2]["json"]["query"]


def test_ashby_data_consent_agrees_unless_told_otherwise():
    form = [{"path": "_systemfield_data_consent_ack", "label": "Data Consent", "type": "ValueSelect",
             "required": True, "options": ["I agree", "No, I do not agree"]}]
    answers, unanswered = AshbyAdapter().plan(form, {}, PROFILE, None)
    assert unanswered == [] and answers[0]["value"] == "I agree"
    prof = {**PROFILE, "extra_answers": [("data consent", "No, I do not agree")]}
    assert AshbyAdapter().plan(form, {}, prof, None)[0][0]["value"] == "No, I do not agree"


class _Req:
    def __init__(self, op, method="POST"):
        self.url = f"https://jobs.ashbyhq.com/api/non-user-graphql?op={op}"
        self.method = method


class _WatchPage:
    def __init__(self):
        self.handlers, self.waited = {}, 0

    def on(self, event, fn):
        self.handlers[event] = fn

    def remove_listener(self, event, fn):
        self.handlers.pop(event, None)

    def wait_for_timeout(self, ms):
        self.waited += ms


@pytest.mark.parametrize("op", ["ApiSubmitSingleApplicationFormAction", "ApiSubmitMultipleFormsAction"])
def test_ashby_submit_watch_sees_both_submit_mutations(op):
    page = _WatchPage()
    watch = SubmitWatch(page)
    page.handlers["request"](_Req("ApiSetFormValue"))
    assert not watch.fired()
    page.handlers["request"](_Req(op))
    assert watch.fired()
    watch.close()
    assert page.handlers == {}


def test_ashby_submit_watch_settles_pending_autosaves():
    page = _WatchPage()
    watch = SubmitWatch(page)
    page.handlers["request"](_Req("ApiSetFormValue"))
    page.handlers["requestfinished"](_Req("ApiSetFormValue"))
    assert watch.pending == 0
    watch.settle()
    assert page.waited == 1000          # nothing in flight → only the quiet period


# ── submit_and_confirm: re-click an ignored Submit, never a sent one ─────────

class _Btn:
    def __init__(self, page):
        self.page = page

    def click(self, timeout=0):
        self.page.clicks += 1
        self.page.on_click(self.page.clicks)


class _SubmitPage:
    """Submit button page. ``on_click(n)`` decides what the n-th click does."""
    def __init__(self, on_click):
        self.clicks, self.on_click, self.url, self.success = 0, on_click, "https://x/apply", False

    def locator(self, sel):
        page = self

        class _L:
            first = None

            def count(self):
                return 1

            def is_visible(self):
                return True

            def click(self, timeout=0):
                _Btn(page).click()
        loc = _L()
        loc.first = loc
        return loc

    def get_by_text(self, txt, exact=False):
        page = self

        class _T:
            @property
            def first(self):
                return self

            def is_visible(self):
                return page.success and txt == "Thank you"
        return _T()

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, *a):
        return []


def _submit(page, fired):
    from src.jobapply.tools.ats_apply_tool import submit_and_confirm
    return submit_and_confirm(page, {"platform": "x", "token": "t", "job_id": "1"}, {}, dry_run=False, label="X",
                              submit_selectors=["button"], success_texts=("Thank you",),
                              fired=fired)


def test_ignored_submit_click_is_retried():
    sent = []

    def on_click(n):
        if n == 2:                       # the first click was swallowed
            sent.append(n)
            page.success = True
    page = _SubmitPage(on_click)
    entry = _submit(page, lambda: bool(sent))
    assert entry["status"] == "submitted" and page.clicks == 2


def test_submit_that_never_fires_is_a_retryable_failure():
    page = _SubmitPage(lambda n: None)
    entry = _submit(page, lambda: False)
    assert entry["status"] == "failed" and "never sent" in entry["reason"]
    assert page.clicks == 3              # 1 + 2 re-clicks, then give up


def test_submit_that_fired_is_never_clicked_again():
    page = _SubmitPage(lambda n: None)   # sent, but no confirmation page
    entry = _submit(page, lambda: page.clicks >= 1)
    assert page.clicks == 1
    assert entry["status"] == "unconfirmed"   # may have been sent → blocks a resend


# ── Workable ─────────────────────────────────────────────────────────────────

def test_workable_discover_uses_account_name_and_paginates():
    page1 = {"results": _fixture("workable_jobs.json")["results"][:2], "nextPage": "tok"}
    page2 = {"results": _fixture("workable_jobs.json")["results"][2:]}

    class Paged(_Client):
        def post(self, url, json=None):
            self.calls.append(("POST", url, {"json": json}))
            return _Resp(page2 if json.get("token") else page1)

    client = Paged({"api/v1/accounts/huggingface": {"name": "Hugging Face"}})
    jobs = WorkableAdapter().discover(client, BoardRef("workable", "huggingface"))
    assert len(jobs) == len(_fixture("workable_jobs.json")["results"])
    assert jobs[0]["company"] == "Hugging Face" and jobs[0]["apply_url"].endswith("/apply/")
    assert [c[2]["json"] for c in client.calls if c[0] == "POST"] == [{}, {"token": "tok"}]


def test_workable_plan_from_real_form():
    client = _Client({"/form": _fixture("workable_form.json")})
    form = WorkableAdapter().load_form(client, {"job_id": "0BD8C06DB3"})
    answers, unanswered = WorkableAdapter().plan(form, {"location": "United States (Remote)"}, PROFILE, None)
    got = {a["field"]: a["value"] for a in answers}
    assert got["firstname"] == "Ada" and got["phone"] == "+1 415 555 0100"
    assert got["CA_47143"] == "https://github.com/ada"            # "Github profile" custom field
    assert got["CA_10627"] == "2 weeks"                           # notice-period dropdown
    assert len(unanswered) == 2                                   # two essays → need the LLM


def test_workable_trap_questions_are_never_guessed():
    """Hugging Face asks whether the first answer starts with a phrase from the
    job ad; nothing in the profile can answer that, so the job is skipped."""
    client = _Client({"/form": _fixture("workable_form_trap.json")})
    form = WorkableAdapter().load_form(client, {"job_id": "DB4D7C0EC8"})
    answers, unanswered = WorkableAdapter().plan(form, {"location": "France (Remote)"}, PROFILE, None)
    assert any("exact phrase" in u for u in unanswered)
    contrib = next(f["id"] for f in form if f["label"].startswith("Share 2"))
    assert contrib not in {a["field"] for a in answers}           # not the GitHub profile URL


def test_workable_llm_answers_required_essays():
    client = _Client({"/form": _fixture("workable_form.json")})
    form = WorkableAdapter().load_form(client, {"job_id": "x"})
    answers, unanswered = WorkableAdapter().plan(form, {"location": "US"}, PROFILE,
                                                 lambda label, kind, options: "Because of the Hub.")
    assert unanswered == []
    assert sum(1 for a in answers if a["value"] == "Because of the Hub.") == 2


# ── SmartRecruiters (discovery + browser apply) ─────────────────────────────────────────

def test_smartrecruiters_discover_and_applies_in_the_browser():
    client = _Client({"companies/Ubisoft2/postings": _fixture("smartrecruiters_postings.json")})
    adapter = SmartRecruitersAdapter()
    jobs = adapter.discover(client, BoardRef("smartrecruiters", "Ubisoft2"))
    assert jobs and jobs[0]["company"] == "Ubisoft" and jobs[0]["url"].startswith("https://jobs.smartrecruiters.com/Ubisoft2/")
    assert adapter.can_apply is True and adapter.plans_in_browser is True
    assert adapter.manual_reason_for(jobs[0], {"email": "a@b.c"}) is None


def test_smartrecruiters_unknown_company_raises():
    client = _Client({"postings": {"content": [], "totalFound": 0}})
    with pytest.raises(RuntimeError, match="unknown company"):
        SmartRecruitersAdapter().discover(client, BoardRef("smartrecruiters", "nope"))


# ── Greenhouse adapter shares the greenhouse_apply ledger ────────────────────

def test_greenhouse_adapter_reads_and_writes_both_ledgers(tmp_path, monkeypatch):
    from src.jobapply.tools import greenhouse_apply_tool as gh
    gh_ledger = tmp_path / "gh.json"
    monkeypatch.setenv("GREENHOUSE_LEDGER", str(gh_ledger))
    job = {"platform": "greenhouse", "token": "figma", "job_id": "1", "title": "Eng", "company": "Figma"}
    gh.record_applied(str(gh_ledger), job)                        # applied via greenhouse_apply
    adapter = GreenhouseAdapter()
    assert adapter.already_applied(job, {}) is True
    job2 = {**job, "job_id": "2"}
    adapter.record(str(tmp_path / "ats.json"), job2)
    assert "greenhouse:figma/2" in ats.load_ledger(str(tmp_path / "ats.json"))
    assert ats.load_ledger(str(gh_ledger))["figma/2"]["status"] == "applied"
    # An unconfirmed submit is "pending" in both, and read back as pending.
    job3 = {**job, "job_id": "3"}
    adapter.record(str(tmp_path / "ats.json"), job3, status="pending")
    assert ats.load_ledger(str(gh_ledger))["figma/3"]["status"] == "pending"
    assert adapter.ledger_status(job3, {}) == "pending"
    assert adapter.ledger_status(job2, {}) == "applied"


# ── shared runner (fake adapters, no browser) ────────────────────────────────

class _FakeAdapter(ats.Adapter):
    def __init__(self, platform, jobs, *, can_apply=True, unanswered=(), apply_status="prepared"):
        self.platform, self.label, self.can_apply = platform, platform.title(), can_apply
        self._jobs, self._unanswered, self._status = jobs, list(unanswered), apply_status
        self.applied: list[str] = []

    def discover(self, client, ref):
        if ref.company == "boom":
            raise RuntimeError("API down")
        return [{"platform": self.platform, "token": ref.company, "job_id": j[0], "title": j[1],
                 "company": ref.company, "location": j[2], "url": f"u/{j[0]}", "apply_url": f"a/{j[0]}"}
                for j in self._jobs]

    def load_form(self, client, job):
        return {}

    def plan(self, form, job, profile, answer_fn):
        return ([{"field": "x", "kind": "text", "value": "v", "label": "X"}],
                self._unanswered if job["job_id"] == "bad" else [])

    def apply(self, page, job, answers, dry_run, log):
        self.applied.append(job["job_id"])
        submitted = self._status == "submitted"
        return {**ats.entry_for(job, answers), "status": self._status, "submitted": submitted}


@pytest.fixture
def runner(tmp_path, mocker):
    resume = tmp_path / "cv.pdf"
    resume.write_bytes(b"%PDF")
    page = mocker.MagicMock()
    browser = mocker.MagicMock()
    browser.new_context.return_value.new_page.return_value = page
    browser.is_connected.return_value = True
    page.is_closed.return_value = False
    launch = mocker.patch.object(ats, "launch_browser", return_value=browser)
    mocker.patch("playwright.sync_api.sync_playwright")

    def run(adapters, **kw):
        args = dict(first_name="Ada", last_name="L", email="a@b.c", resume_path=str(resume),
                    ledger_path=str(tmp_path / "ledger.json"), client=_Client({}),
                    adapters=adapters, max_applications=10)
        return ats.run_ats_apply(**{**args, **kw})
    run.launch, run.page = launch, page
    return run


def test_runner_routes_boards_filters_and_lists_manual(runner):
    lever = _FakeAdapter("lever", [("1", "Backend Engineer", "Taipei"), ("2", "Designer", "Taipei")])
    sr = _FakeAdapter("smartrecruiters", [("9", "Backend Engineer", "Berlin")], can_apply=False)
    out = runner({"lever": lever, "smartrecruiters": sr},
                 boards="lever:acme, smartrecruiters:Beta, not a board",
                 keywords="backend")
    assert lever.applied == ["1"]                                  # Designer filtered by keyword
    assert [m["job_id"] for m in out["manual"]] == ["9"] and out["manual_count"] == 1
    assert sr.applied == []
    assert any("not a recognised ATS board" in w for w in out["warnings"])
    assert "listed for manual apply" in out["summary"]


def test_applied_before_counts_applications_sent_by_other_job_types(runner, tmp_path, monkeypatch):
    """Point72 was told "No" after two greenhouse_apply submissions (live 2027-01-02)."""
    from src.jobapply.core.profile import with_job_location
    from src.jobapply.core.rules import rule_answer
    gh_ledger = tmp_path / "gh.json"
    gh_ledger.write_text(json.dumps({
        "acme/1": {"title": "Eng", "company": "Acme", "status": "applied"},
        "old/1": {"title": "Eng", "company": "Old"},                          # before statuses
        "busy/1": {"title": "Eng", "company": "Busy", "status": "claimed"}}))
    monkeypatch.setenv("GREENHOUSE_LEDGER", str(gh_ledger))
    seen = {}

    class _Asks(_FakeAdapter):
        def plan(self, form, job, profile, answer_fn):
            seen[job["token"]] = rule_answer(
                f"Have you previously applied to work at {job['company']}?",
                with_job_location(profile, None, job["company"]))
            return super().plan(form, job, profile, answer_fn)

    lever = _Asks("lever", [("1", "Backend Engineer", "Taipei")])
    runner({"lever": lever}, boards="lever:acme, lever:old, lever:busy, lever:new",
           extra_answers="previously applied to work at: No")
    assert seen == {"acme": "Yes", "old": "Yes", "busy": "No", "new": "No"}


def test_runner_opens_a_new_browser_after_the_window_was_closed(runner):
    """A headed run's window can be closed by the person at the screen. Seen
    live: every later job then failed with TargetClosedError, 0 of 73 applied."""
    lever = _FakeAdapter("lever", [("1", "Backend Engineer", "Taipei"),
                                   ("2", "Backend Engineer", "Taipei"),
                                   ("3", "Backend Engineer", "Taipei")])
    runner.page.is_closed.side_effect = [False, True, False, False, False, False]
    logs = []
    out = runner({"lever": lever}, boards="lever:acme", log=logs.append)
    assert lever.applied == ["1", "2", "3"] and out["applied_count"] == 3
    assert runner.launch.call_count == 2
    assert any("opening a new one" in m for m in logs)


def test_runner_one_browser_serves_every_job_while_it_lives(runner):
    lever = _FakeAdapter("lever", [("1", "Backend Engineer", "Taipei"),
                                   ("2", "Backend Engineer", "Taipei")])
    runner({"lever": lever}, boards="lever:acme")
    assert runner.launch.call_count == 1


def test_runner_exclude_keywords_leaves_titles_out(runner):
    """Seen live: "Platform Engineer" matched "Engineering Manager, Platform"
    and 7 manager roles were applied to."""
    lever = _FakeAdapter("lever", [("1", "Platform Engineer", "Taipei"),
                                   ("2", "Engineering Manager, Platform", "Taipei"),
                                   ("3", "Manager, Software Engineering - AI Platform", "Taipei"),
                                   ("4", "Engineer, Management Platform", "Taipei")])
    out = runner({"lever": lever}, boards="lever:acme", keywords="platform engineer",
                 exclude_keywords="manager, director")
    assert lever.applied == ["1", "4"]            # whole words: "management" is not "manager"
    assert out["excluded_by_title"] == 2


def test_runner_job_url_is_never_excluded(runner):
    lever = _FakeAdapter("lever", [("11111111-1111-1111-1111-111111111111", "Engineering Manager", "Paris")])
    runner({"lever": lever}, boards="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111",
           exclude_keywords="manager")
    assert lever.applied == ["11111111-1111-1111-1111-111111111111"]


def test_runner_job_url_bypasses_filters(runner):
    lever = _FakeAdapter("lever", [("11111111-1111-1111-1111-111111111111", "Designer", "Paris")])
    runner({"lever": lever}, boards="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111",
           keywords="backend", location="Taipei")
    assert lever.applied == ["11111111-1111-1111-1111-111111111111"]


def test_runner_skips_unanswerable_and_never_opens_browser_for_it(runner):
    lever = _FakeAdapter("lever", [("bad", "Backend", "X")], unanswered=["Why us?"])
    out = runner({"lever": lever}, boards="lever:acme")
    assert lever.applied == [] and out["skipped"][0]["unanswered"] == ["Why us?"]
    runner.launch.assert_not_called()


def test_runner_ledger_records_only_confirmed_and_skips_next_time(runner, tmp_path):
    lever = _FakeAdapter("lever", [("1", "Backend", "X")], apply_status="submitted")
    out = runner({"lever": lever}, boards="lever:acme", dry_run=False)
    assert out["submitted_count"] == 1
    assert "lever:acme/1" in ats.load_ledger(str(tmp_path / "ledger.json"))
    again = runner({"lever": lever}, boards="lever:acme", dry_run=False)
    assert again["skipped"][0]["reason"] == "already applied (ledger)" and lever.applied == ["1"]


def test_runner_dry_run_prepared_is_not_ledgered(runner, tmp_path):
    lever = _FakeAdapter("lever", [("1", "Backend", "X")])
    out = runner({"lever": lever}, boards="lever:acme")
    assert out["applied"][0]["status"] == "prepared"
    assert ats.load_ledger(str(tmp_path / "ledger.json")) == {}


def test_runner_caps_per_board_and_interleaves(runner):
    lever = _FakeAdapter("lever", [("1", "Backend A", "X"), ("2", "Backend B", "X"), ("3", "Backend C", "X")])
    out = runner({"lever": lever}, boards="lever:a, lever:b", max_per_board=1)
    assert sorted((e["token"], e["job_id"]) for e in out["applied"]) == [("a", "1"), ("b", "1")]


def test_runner_relevance_gate_and_failing_discovery(runner):
    lever = _FakeAdapter("lever", [("1", "Backend", "X"), ("2", "Manager", "X")])
    out = runner({"lever": lever}, boards="lever:acme, lever:boom",
                 relevance_fn=lambda title, meta: ("Manager" not in title, "no managers"))
    assert lever.applied == ["1"] and out["filtered_count"] == 1
    assert any("boom" in w and "API down" in w for w in out["warnings"])


def test_runner_errors_without_resume_or_boards(runner, tmp_path):
    out = runner({}, boards="", resume_path=str(tmp_path / "cv.pdf"))
    assert "No usable boards" in out["error"]
    out = runner({"lever": _FakeAdapter("lever", [("1", "Backend", "X")])}, boards="lever:x",
                 resume_path=str(tmp_path / "missing.pdf"))
    assert "Resume file not found" in out["error"]
    # Nothing to auto-apply to (the board has no matching job): no résumé needed.
    out = runner({"lever": _FakeAdapter("lever", [("1", "Sales", "X")])}, boards="lever:x",
                 keywords="backend", resume_path=str(tmp_path / "missing.pdf"))
    assert "error" not in out and out["jobs_found"] == 0


def test_runner_unsupported_platform_warns(runner):
    out = runner({"lever": _FakeAdapter("lever", [])}, boards="https://acme.wd1.myworkdayjobs.com/x")
    assert any("workday is not supported" in w for w in out["warnings"])


def test_tool_wrapper_never_raises(mocker):
    mocker.patch.object(ats, "run_ats_apply", side_effect=RuntimeError("boom"))
    out = ats.ATSApplyTool()._run(boards="lever:x", first_name="a", last_name="b", email="c")
    assert out["error"] == "RuntimeError: boom" and out["applied"] == []


# ── flow wiring ──────────────────────────────────────────────────────────────

def test_flow_passes_profile_and_llm_callbacks(mocker):
    from src.jobapply.flows.ats_apply_flow import ATSApplyFlow
    run = mocker.patch("src.jobapply.flows.ats_apply_flow.run_ats_apply",
                       return_value={"applied": [], "jobs_found": 0})
    mocker.patch("src.jobapply.flows.ats_apply_flow.append_log")
    mocker.patch("src.jobapply.flows.greenhouse_apply_flow.append_log")
    mocker.patch("src.automation.harness.provider.resolve", return_value=(object(), "p", "m"))
    flow = ATSApplyFlow()
    out = flow.kickoff(inputs={"boards": "lever:acme", "first_name": "Ada", "last_name": "L",
                               "email": "a@b.c", "task_filter": "backend only",
                               "candidate_background": "10 years Python", "dry_run": True})
    kw = run.call_args.kwargs
    assert kw["boards"] == "lever:acme" and kw["dry_run"] is True
    assert callable(kw["relevance_fn"]) and callable(kw["answer_fn"])
    assert json.loads(out) == {"applied": [], "jobs_found": 0}


def test_flow_passes_the_job_type_and_remote_scope_filters(mocker):
    from src.jobapply.flows.ats_apply_flow import ATSApplyFlow
    run = mocker.patch("src.jobapply.flows.ats_apply_flow.run_ats_apply",
                       return_value={"applied": [], "jobs_found": 0})
    mocker.patch("src.jobapply.flows.ats_apply_flow.append_log")
    ATSApplyFlow().kickoff(inputs={"sources": "himalayas", "first_name": "Ada", "last_name": "L",
                                   "email": "a@b.c", "employment_types": "contract, part_time",
                                   "remote_scope": "worldwide, asia", "include_unknown_type": False})
    kw = run.call_args.kwargs
    assert kw["employment_types"] == "contract, part_time" and kw["remote_scope"] == "worldwide, asia"
    assert kw["include_unknown_type"] is False
    # Defaults when the payload doesn't say: no filter, unknown types kept.
    ATSApplyFlow().kickoff(inputs={"sources": "himalayas", "first_name": "Ada", "last_name": "L",
                                   "email": "a@b.c"})
    kw = run.call_args.kwargs
    assert (kw["employment_types"], kw["remote_scope"], kw["include_unknown_type"]) == ("", "", True)


def test_filter_fields_declare_their_types_and_defaults():
    from src.automation.spec import REGISTRY
    fields = {f.name: f for f in REGISTRY["ats_apply"].fields}
    assert fields["employment_types"].type == "text" and not fields["employment_types"].required
    assert fields["remote_scope"].type == "text" and not fields["remote_scope"].default
    assert fields["include_unknown_type"].type == "checkbox" and fields["include_unknown_type"].default is True
    # greenhouse_apply has no discovery sources, so no source filters either.
    assert "employment_types" not in {f.name for f in REGISTRY["greenhouse_apply"].fields}


def test_flow_requires_boards_and_contact(mocker):
    from src.jobapply.flows.ats_apply_flow import ATSApplyFlow
    mocker.patch("src.jobapply.flows.ats_apply_flow.append_log")
    with pytest.raises(Exception, match="boards"):
        ATSApplyFlow().kickoff(inputs={"first_name": "a", "last_name": "b", "email": "c"})


def test_ats_apply_registered_with_shared_fields():
    from src.automation.spec import REGISTRY
    spec, gh = REGISTRY["ats_apply"], REGISTRY["greenhouse_apply"]
    names = [f.name for f in spec.fields]
    after_boards = ("boards", "sources", "exclude_keywords", "employment_types", "remote_scope", "include_unknown_type",
                    "resolve_employers", "expand_career_pages")
    extra = {"boards": after_boards, "tailor_resume": ("tailor_resume", "tailor_platforms")}
    assert names == [n for f in gh.fields for n in extra.get(f.name, (f.name,))]
    assert not next(f for f in spec.fields if f.name == "boards").required   # boards or sources
    assert "lever:palantir" in next(f for f in spec.fields if f.name == "boards").placeholder
    assert spec.canary and spec.canary.source == "src.jobapply.tools.ats_lever"


def test_smartrecruiters_paginates_by_offset():
    pages = {0: {"content": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}], "totalFound": 3},
             2: {"content": [{"id": "3", "name": "C"}], "totalFound": 3}}

    class Paged(_Client):
        def get(self, url, params=None):
            self.calls.append(("GET", url, params))
            return _Resp(pages[params["offset"]])

    client = Paged({})
    jobs = SmartRecruitersAdapter().discover(client, BoardRef("smartrecruiters", "Acme"))
    assert [j["job_id"] for j in jobs] == ["1", "2", "3"]
    assert [c[2]["offset"] for c in client.calls] == [0, 2]


# ── review fixes (PR #109) ───────────────────────────────────────────────────

from src.jobapply.tools.ats_common import profile_url_field, url_path_has  # noqa: E402


@pytest.mark.parametrize("label,site", [
    ("LinkedIn", "linkedin"), ("Linkedin (optional)", "linkedin"), ("GitHub profile", "github"),
    ("What is your LinkedIn URL?", "linkedin"), ("Please share your LinkedIn profile", "linkedin"),
    ("Please provide a link to your LinkedIn", "linkedin"), ("List your GitHub URL", "github"),
    ("Portfolio URL", "website"),
    ("Why GitHub?", None), ("Describe your LinkedIn presence", None), ("Do you have a blog?", None),
    ("Share 2-3 of your open-source contributions with links (GitHub PRs)", None),
])
def test_profile_url_field_is_one_rule_for_both_paths(label, site):
    """standard_for_label and rule_answer must agree on what a profile-URL field is."""
    assert profile_url_field(label) == site
    std = standard_for_label(label)
    assert std == site
    expected = {"linkedin": PROFILE["linkedin_url"], "github": PROFILE["github_url"],
                "website": PROFILE["github_url"], None: None}[site]
    assert rule_answer(label, PROFILE) == expected


def test_why_github_text_field_is_not_filled_with_the_url():
    ashby = [{"path": "q", "label": "Why GitHub?", "type": "String", "required": True, "options": []}]
    answers, unanswered = AshbyAdapter().plan(ashby, {}, PROFILE, None)
    assert answers == [] and unanswered == ["Why GitHub?"]
    workable = [{"id": "q", "label": "Why GitHub?", "type": "text", "required": True,
                 "single": True, "options": []}]
    answers, _ = WorkableAdapter().plan(workable, {}, PROFILE, lambda *a: "Because of Copilot.")
    assert answers[0]["value"] == "Because of Copilot."          # the LLM answers, not the URL


def test_notice_period_parsing_edge_cases():
    today = date(2026, 11, 19)
    assert start_date_from_notice("not sure, let me know", today) is None   # "know" is not "now"
    assert start_date_from_notice("1.5 months", today) is None              # not "5 months"
    assert start_date_from_notice("available now", today) == today


@pytest.mark.parametrize("url", ["https://evilgreenhouse.io/figma", "https://notgreenhouse.io/figma/jobs/1"])
def test_lookalike_greenhouse_hosts_are_rejected(url):
    from src.jobapply.tools.greenhouse_apply_tool import parse_board_ref as gh_parse
    assert parse_board_ref(url) is None and gh_parse(url) is None


def test_smartrecruiters_oneclick_company_is_validated():
    bad = "https://jobs.smartrecruiters.com/oneclick-ui/company/x?dcr_ci=Evil%2F..%3Fq%3D1"
    assert parse_board_ref(bad) is None


def test_url_path_has_matches_whole_segments_only():
    assert url_path_has("https://jobs.lever.co/acme/123/thanks", ("thanks",))
    assert not url_path_has("https://jobs.lever.co/thanksgiving-co/123/apply", ("thanks",))
    assert not url_path_has("https://apply.workable.com/success-team/j/ABC/apply/", ("success",))


def test_unconfirmed_submission_is_pending_counts_toward_cap_and_is_never_resent(runner, tmp_path):
    lever = _FakeAdapter("lever", [("1", "Backend A", "X"), ("2", "Backend B", "X")],
                         apply_status="unconfirmed")
    out = runner({"lever": lever}, boards="lever:acme", dry_run=False, max_applications=1)
    assert lever.applied == ["1"]                                  # cap 1: job 2 never attempted
    assert out["submitted_count"] == 0 and out["unconfirmed_count"] == 1
    led = ats.load_ledger(str(tmp_path / "ledger.json"))
    assert led["lever:acme/1"]["status"] == "pending"
    assert "unconfirmed" in out["summary"]

    again = runner({"lever": lever}, boards="lever:acme", dry_run=False, max_applications=1)
    assert lever.applied == ["1", "2"]                             # job 1 not resent
    assert "never confirmed" in again["skipped"][0]["reason"]


@pytest.mark.parametrize("status,sent", [("needs_verification", True), ("account_unverified", False)])
def test_only_an_application_that_may_be_sent_is_pending(runner, tmp_path, status, sent):
    """Workday, live 2026-12-23: nine jobs stopped at "verify your account" were
    recorded as maybe-sent, so they were never tried again after verifying."""
    wday = _FakeAdapter("workday", [("Eng_R1", "Backend", "X")], apply_status=status)
    run = dict(boards="workday:acme.wd1/External", dry_run=False, max_applications=1)
    out = runner({"workday": wday}, **run)
    assert out["submitted_count"] == 0 and out["unconfirmed_count"] == int(sent)
    assert len(ats.load_ledger(str(tmp_path / "ledger.json"))) == int(sent)
    assert out["skipped"][0]["status"] == status                   # reported either way
    runner({"workday": wday}, **run)
    assert wday.applied == ["Eng_R1"] * (1 if sent else 2)         # retried only when nothing was sent


def test_a_platform_that_keeps_asking_for_a_code_is_left_alone_for_the_run(runner, tmp_path):
    """Greenhouse, 2026-12-28: 27 codes in a row, each leaving one more job "pending"."""
    jobs = [(str(n), "Backend", "X") for n in range(1, 7)]
    gh, lever = (_FakeAdapter(p, jobs, apply_status=s) for p, s in
                 (("greenhouse", "needs_verification"), ("lever", "submitted")))
    out = runner({"greenhouse": gh, "lever": lever}, boards="greenhouse:acme, lever:acme",
                 dry_run=False, max_applications=50)
    assert gh.applied == ["1", "2", "3"] and len(lever.applied) == 6    # other platforms go on
    assert "3 job(s) not tried" in out["warnings"][0]
    ledger = ats.load_ledger(str(tmp_path / "ledger.json"))
    assert [e["status"] for e in ledger.values()].count("pending") == 3  # the rest can be tried later


def test_a_confirmed_application_resets_the_code_streak(runner):
    gh = _FakeAdapter("greenhouse", [(str(n), "Backend", "X") for n in range(1, 8)])
    statuses = iter(["needs_verification", "needs_verification", "submitted"] * 3)
    real = gh.apply

    def apply(*a):
        gh._status = next(statuses)
        return real(*a)
    gh.apply = apply
    out = runner({"greenhouse": gh}, boards="greenhouse:acme", dry_run=False, max_applications=50)
    assert len(gh.applied) == 7 and not any("not tried" in w for w in out["warnings"])


def test_dry_run_unconfirmed_is_not_ledgered(runner, tmp_path):
    lever = _FakeAdapter("lever", [("1", "Backend", "X")], apply_status="unconfirmed")
    runner({"lever": lever}, boards="lever:acme", dry_run=True)
    assert ats.load_ledger(str(tmp_path / "ledger.json")) == {}


def test_manual_jobs_are_still_listed_after_the_cap(runner):
    lever = _FakeAdapter("lever", [("1", "Backend", "X"), ("2", "Backend", "X")])
    sr = _FakeAdapter("smartrecruiters", [("9", "Backend", "Y"), ("8", "Backend", "Y")], can_apply=False)
    out = runner({"lever": lever, "smartrecruiters": sr},
                 boards="lever:acme, smartrecruiters:Beta", max_applications=1)
    assert lever.applied == ["1"]
    assert sorted(m["job_id"] for m in out["manual"]) == ["8", "9"]


def test_greenhouse_pending_blocks_both_job_types(tmp_path, monkeypatch):
    from src.jobapply.tools import greenhouse_apply_tool as gh
    monkeypatch.setenv("GREENHOUSE_LEDGER", str(tmp_path / "gh.json"))
    job = {"platform": "greenhouse", "token": "figma", "job_id": "7", "title": "Eng", "company": "Figma"}
    GreenhouseAdapter().record(str(tmp_path / "ats.json"), job, status="pending")
    assert ats.load_ledger(str(tmp_path / "ats.json"))["greenhouse:figma/7"]["status"] == "pending"
    assert "figma/7" in gh.load_ledger(str(tmp_path / "gh.json"))


class _Opts:
    def __init__(self, texts):
        self.texts, self.clicked = texts, []

    def count(self):
        return len(self.texts)

    def all_inner_texts(self):
        return list(self.texts)

    def nth(self, i):
        outer = self
        return type("O", (), {"click": lambda self, timeout=0: outer.clicked.append(outer.texts[i])})()


class _AcPage:
    def __init__(self, texts):
        self.opts = _Opts(texts)
        self.keyboard = type("K", (), {"press": lambda *_: None})()

    def locator(self, _sel):
        return self.opts

    def wait_for_timeout(self, _ms):
        pass


class _Input:
    def click(self, timeout=0):
        pass

    def is_editable(self, timeout=0):
        return True

    def fill(self, _v):
        pass

    def press_sequentially(self, _v, delay=0):
        pass


def test_pick_autocomplete_never_clicks_a_non_matching_option():
    page = _AcPage(["Taichung, Taiwan", "Tainan, Taiwan"])
    assert ats.pick_autocomplete(page, _Input(), "Taipei", "x", want="Taipei, Taiwan") is False
    assert page.opts.clicked == []


def test_pick_autocomplete_falls_back_to_city_then_first_without_want():
    page = _AcPage(["Taipei, Taipei City, TWN", "Taipei County, TWN"])
    assert ats.pick_autocomplete(page, _Input(), "Taipei", "x", want="Taipei, Taiwan", also=("Taipei",))
    assert page.opts.clicked == ["Taipei, Taipei City, TWN"]
    page = _AcPage(["A", "B"])
    assert ats.pick_autocomplete(page, _Input(), "a", "x") and page.opts.clicked == ["A"]


def test_runner_resume_folder_uploads_the_variant_matching_each_title(runner, tmp_path):
    folder = tmp_path / "cvs"
    folder.mkdir()
    for n in ("swe_template.pdf", "ai_eng_template.pdf", "infra_eng_template.pdf"):
        (folder / n).write_bytes(b"%PDF")
    seen = {}

    class _Recording(_FakeAdapter):
        def plan(self, form, job, profile, answer_fn):
            seen[job["title"]] = profile["resume_path"].rsplit("/", 1)[1]
            return super().plan(form, job, profile, answer_fn)

    lever = _Recording("lever", [("1", "Machine Learning Engineer", "X"),
                                 ("2", "Site Reliability Engineer", "X"),
                                 ("3", "Backend Engineer", "X")])
    out = runner({"lever": lever}, boards="lever:acme", resume_path=str(folder))
    assert seen == {"Machine Learning Engineer": "ai_eng_template.pdf",
                    "Site Reliability Engineer": "infra_eng_template.pdf",
                    "Backend Engineer": "swe_template.pdf"}
    assert [e.get("resume") for e in out["applied"]] == \
        ["ai_eng_template.pdf", "infra_eng_template.pdf", "swe_template.pdf"]


# --- remote_scope also filters the employer board's own location (live 2026-12-22) ---

def test_outside_scope_drops_jobs_pinned_to_other_countries():
    from src.jobapply.tools.ats_apply_tool import _outside_scope
    scope = ("Taiwan", "Asia", "APAC")
    for loc in ("Remote (United States)", "Canada Remote", "US | Remote | United States (Remote)",
                "Remote - India", "Remote, USA"):
        assert _outside_scope(loc, scope), loc
    for loc in ("Remote", "", "Remote - Worldwide", "Anywhere", "Taipei, Taiwan", "Remote (APAC)"):
        assert not _outside_scope(loc, scope), loc


def test_discover_applies_remote_scope_only_to_sourced_refs(monkeypatch):
    from src.jobapply.tools import ats_apply_tool as t
    from src.jobapply.tools.ats_router import BoardRef
    jobs = [{"platform": "greenhouse", "token": "acme", "job_id": "1", "title": "Software Engineer",
             "location": "Remote (United States)"},
            {"platform": "greenhouse", "token": "acme", "job_id": "2", "title": "Software Engineer",
             "location": "Remote - Worldwide"}]
    monkeypatch.setattr(t, "discover_with_hint", lambda *a, **k: list(jobs))
    ref = BoardRef("greenhouse", "acme")
    stats: dict = {}
    picked, _ = t._discover(None, [ref], {"greenhouse": object()}, ["software engineer"], [],
                            lambda *_: None, [], {ref}, ("Taiwan", "APAC"), stats)
    assert [j["job_id"] for j in picked] == ["2"] and stats == {"filtered_by_scope": 1}
    # A board the user pasted is their pick: no scope filter.
    picked, _ = t._discover(None, [ref], {"greenhouse": object()}, ["software engineer"], [],
                            lambda *_: None, [], set(), ("Taiwan", "APAC"), {})
    assert [j["job_id"] for j in picked] == ["1", "2"]


# ── Lever is manual by default (hCaptcha) ────────────────────────────────────

class _LeverBoard(LeverAdapter):
    def discover(self, client, ref, search=()):
        return [{"platform": "lever", "token": "acme", "job_id": i, "title": "AI Engineer", "company": "acme",
                 "location": "Remote", "url": f"u/{i}", "apply_url": f"u/{i}/apply"} for i in ("new", "maybe", "done")]


def test_lever_jobs_are_manual_and_seen_ones_are_not_offered_again(runner, tmp_path, monkeypatch):
    monkeypatch.delenv("ATS_LEVER_AUTO_APPLY", raising=False)
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"lever:acme/maybe": {"status": "pending"}, "lever:acme/done": {"status": "applied"}}))
    out = runner({"lever": _LeverBoard()}, boards="lever:acme", dry_run=False)
    assert [m["job_id"] for m in out["manual"]] == ["new"] and "hCaptcha" in out["manual"][0]["reason"]
    reasons = {s["job_id"]: s["reason"] for s in out["skipped"]}
    assert "never confirmed" in reasons["maybe"] and reasons["done"] == "already applied (ledger)"
    assert out["applied_count"] == out["unconfirmed_count"] == 0
    runner.launch.assert_not_called()


def test_lever_form_filling_can_be_switched_back_on(monkeypatch):
    monkeypatch.setenv("ATS_LEVER_AUTO_APPLY", "1")
    assert LeverAdapter().manual_reason_for({}) is None


# ── links whose id / spelling differs from the board's listing ───────────────

def test_lever_site_name_is_retried_as_written():
    """Lever site names are case-sensitive (jobs.lever.co/Gogolook, live 2026-12-24)."""
    ref = parse_board_ref("https://jobs.lever.co/Gogolook/50e5a14b-8196-4223-9e3e-5ccf1157b002/apply")
    assert (ref.company, ref.site) == ("gogolook", "Gogolook")
    assert ref == BoardRef("lever", "gogolook", ref.job_id)  # the spelling is no part of its identity
    posting = {"id": ref.job_id, "text": "Senior Backend Engineer", "categories": {}}
    client = _Client({"postings/Gogolook": [posting]})
    jobs = LeverAdapter().discover(client, ref)
    assert [j["token"] for j in jobs] == ["gogolook"]        # ledger keys stay lower-case
    assert len(client.calls) == 2


def test_workable_link_with_another_shortcode_finds_the_listed_job():
    listed = {"shortcode": "382B6C687E", "title": "Machine Learning Engineer", "state": "published"}
    client = _Client({"api/v3/accounts/araic/jobs": {"results": [listed]},
                      "api/v2/accounts/araic/jobs/3E95540EBD": listed})
    ref = BoardRef("workable", "araic", "3E95540EBD")
    warnings = []
    picked, _ = ats._discover(client, [ref], {"workable": WorkableAdapter()}, ["nothing"], [],
                            lambda _m: None, warnings)
    assert [(j["job_id"], j["linked_job_id"]) for j in picked] == [("382B6C687E", "3E95540EBD")]
    assert warnings == []
    # A lead resolved to this ref counts as found under the listed id.
    assert ats._unresolve({ref: {"title": "x"}}, picked, [], {"resolved": [], "resolved_count": 1}) == []


def test_unknown_job_is_still_reported_not_found():
    client = _Client({"api/v3/accounts/araic/jobs": {"results": [
        {"shortcode": "382B6C687E", "title": "ML", "state": "published"}]}})
    warnings = []
    picked, _ = ats._discover(client, [BoardRef("workable", "araic", "AAAAAAAAAA")],
                            {"workable": WorkableAdapter()}, [], [], lambda _m: None, warnings)
    assert picked == [] and "not found" in warnings[0]
