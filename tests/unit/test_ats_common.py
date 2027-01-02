"""The platform-neutral ATS core (``ats_common``) used by every apply adapter.

The answer rules themselves are exercised in depth through Greenhouse's
``plan_answers`` in ``test_greenhouse_apply.py``; these tests pin the
adapter-facing API: ``Question`` → ``answer_question`` / ``plan_questions``,
title matching, the keyed ledger and the job-location context.
"""
import json

import pytest

from src.jobapply.tools import ats_common as ac
from src.jobapply.tools.ats_common import Question

PROFILE = {
    "first_name": "Ada", "last_name": "Lovelace", "location": "Taipei, Taiwan",
    "years": 4, "salary": "70000 SGD / year", "linkedin_url": "https://linkedin.com/in/ada",
    "work_authorized": True, "needs_sponsorship": False, "authorized_countries": {"taiwan"},
    "languages": "English, Chinese", "programming_languages": "Python, Java",
    "extra_answers": [],
}


def test_text_question_answered_from_profile():
    a = ac.answer_question(Question("q1", "LinkedIn Profile", "text"), PROFILE)
    assert a == {"field": "q1", "kind": "text", "value": "https://linkedin.com/in/ada",
                 "label": "LinkedIn Profile"}


def test_select_maps_years_onto_range_option():
    q = Question("q2", "How many years of experience do you have?", "select",
                 required=True, options=["0-2 years", "3-5 years", "6+ years"])
    assert ac.answer_question(q, PROFILE)["value"] == "3-5 years"


def test_multiselect_picks_every_spoken_language_never_cantonese():
    # "Chinese, Cantonese" is the shorter "Chinese" hit, so only the
    # never-Cantonese rule keeps it out.
    q = Question("q3", "Which languages do you speak?", "multiselect",
                 options=["English", "Chinese, Cantonese", "Mandarin Chinese (Putonghua)", "Japanese"])
    assert ac.answer_question(q, PROFILE)["value"] == ["English", "Mandarin Chinese (Putonghua)"]


def test_unknown_job_country_never_guesses_authorization_even_with_llm():
    asked = []
    profile = ac.with_job_location(PROFILE, "Somewhere")  # no recognisable country
    q = Question("q4", "Are you authorized to work in the country for which you applied?",
                 "select", required=True, options=["Yes", "No"])
    assert ac.answer_question(q, profile, lambda *a: asked.append(a) or "Yes") is None
    assert asked == []


def test_job_location_decides_generic_authorization_question():
    q = Question("q5", "Are you authorized to work in the country for which you applied?",
                 "select", required=True, options=["Yes", "No"])
    assert ac.answer_question(q, ac.with_job_location(PROFILE, "Taipei"), None)["value"] == "Yes"
    assert ac.answer_question(q, ac.with_job_location(PROFILE, "New York, NY"), None)["value"] == "No"
    assert ac.with_job_location(PROFILE, None) is PROFILE


def test_required_single_option_select_is_acknowledged():
    q = Question("q6", "Aceito os termos", "select", required=True, options=["Sim, aceito"])
    assert ac.answer_question(q, PROFILE)["value"] == "Sim, aceito"


def test_required_demographic_select_declines():
    q = Question("q7", "Gender", "select", required=True,
                 options=["Male", "Female", "I don't wish to answer"])
    assert ac.answer_question(q, PROFILE)["value"] == "I don't wish to answer"
    assert ac.decline_option(["Yes", "Prefer not to say"]) == "Prefer not to say"
    assert ac.decline_option(["Yes", "No"]) is None


def test_llm_only_asked_for_required_questions():
    asked = []

    def fn(label, kind, options):
        asked.append(label)
        return "Because I love compilers"

    optional = Question("o", "Anything else you'd like to share?", "text")
    required = Question("r", "Why do you want to work here?", "text", required=True)
    assert ac.answer_question(optional, PROFILE, fn) is None
    assert ac.answer_question(required, PROFILE, fn)["value"] == "Because I love compilers"
    assert asked == ["Why do you want to work here?"]


def test_llm_failure_leaves_question_unanswered():
    def boom(*_a):
        raise RuntimeError("LLM down")

    q = Question("r", "Why do you want to work here?", "text", required=True)
    assert ac.answer_question(q, PROFILE, boom) is None


def test_plan_questions_reports_only_required_gaps():
    qs = [Question("a", "LinkedIn", "text", required=True),
          Question("b", "Favourite colour?", "text", required=True),
          Question("c", "Hobbies", "text"),
          Question("d", "", "text", required=True)]
    answers, unanswered = ac.plan_questions(qs, PROFILE)
    assert [a["field"] for a in answers] == ["a"]
    assert unanswered == ["Favourite colour?", "(unlabelled question)"]


def test_file_questions_are_left_to_the_adapter():
    assert ac.answer_question(Question("f", "Portfolio upload", "file", required=True), PROFILE) is None


def test_match_title_expands_role_shorthand():
    assert ac.match_title("Senior Software Engineer, Backend", "Taipei, Taiwan", ["swe"], ["taipei"])
    assert not ac.match_title("Maintenance Technician", "Taipei", ["ai"], [])
    assert not ac.match_title("Backend Engineer", "Remote - US", ["backend"], ["taipei"])
    assert ac.match_title("Anything", "", [], [])


def test_interleave_round_robins_groups():
    assert ac.interleave([[1, 2, 3], ["a"], [10, 20]]) == [1, "a", 10, 2, 20, 3]


def test_ledger_round_trip_with_adapter_key(tmp_path):
    path = str(tmp_path / "sub" / "ledger.json")
    assert ac.load_ledger(path) == {}
    ac.record_applied(path, "lever:acme/abc-123", {"title": "Eng", "company": "Acme"})
    led = ac.load_ledger(path)
    assert set(led) == {"lever:acme/abc-123"}
    assert led["lever:acme/abc-123"]["company"] == "Acme"
    assert "applied_at" in led["lever:acme/abc-123"]


def test_concurrent_record_applied_loses_no_entries(tmp_path):
    """Several runs of one automation share the ledger (per-type queue > 1):
    parallel writes must not overwrite each other's entries."""
    from concurrent.futures import ThreadPoolExecutor
    path = str(tmp_path / "ledger.json")
    keys = [f"acme/{i}" for i in range(40)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda k: ac.record_applied(path, k, {"title": k}), keys))
    assert set(ac.load_ledger(path)) == set(keys)
    assert not list(tmp_path.glob("*.tmp"))


def test_ledger_claim_blocks_a_second_run_and_sees_new_disk_entries(tmp_path):
    path = str(tmp_path / "ledger.json")
    with ac.ledger_claim(path, "acme/1") as first:
        assert first
        with ac.ledger_claim(path, "acme/1") as second:     # another run, same job
            assert not second
        with ac.ledger_claim(path, "acme/2") as other:      # a different job is fine
            assert other
    with ac.ledger_claim(path, "acme/1") as again:          # released after the attempt
        assert again
    ac.record_applied(path, "acme/3", {"title": "x"})       # applied by another run
    with ac.ledger_claim(path, "acme/3") as late:
        assert not late


_CLAIM_IN_SUBPROCESS = """
import sys, time
from src.jobapply.tools import ats_common as ac
with ac.ledger_claim(sys.argv[1], "acme/1") as claim:
    print("got" if claim else "taken", flush=True)
    time.sleep(1.5)            # hold the claim while the other processes try
"""


def test_ledger_claim_is_exclusive_across_processes(tmp_path):
    """The claim lives in the ledger file under an flock, so separate processes
    sharing a ledger (scripts, extra workers) cannot both apply to one job."""
    import subprocess
    import sys
    path = str(tmp_path / "ledger.json")
    procs = [subprocess.Popen([sys.executable, "-c", _CLAIM_IN_SUBPROCESS, path],
                              stdout=subprocess.PIPE, text=True) for _ in range(4)]
    results = sorted(p.communicate(timeout=30)[0].strip() for p in procs)
    assert results == ["got", "taken", "taken", "taken"]
    assert ac.load_ledger(path) == {}          # released: Submit was never reached


def test_ledger_claim_lifecycle_on_disk(tmp_path):
    path = str(tmp_path / "ledger.json")
    job = {"title": "Eng", "company": "Acme"}
    with ac.ledger_claim(path, "acme/1", job) as claim:
        assert ac.load_ledger(path)["acme/1"]["status"] == "claimed"
        claim.submitting()
        assert ac.load_ledger(path)["acme/1"]["status"] == "pending"
        claim.confirmed()
    entry = ac.load_ledger(path)["acme/1"]
    assert entry["status"] == "applied" and entry["company"] == "Acme"
    with ac.ledger_claim(path, "acme/1") as again:
        assert not again


def test_exception_after_submit_leaves_pending_before_submit_releases(tmp_path):
    path = str(tmp_path / "ledger.json")
    with pytest.raises(RuntimeError):
        with ac.ledger_claim(path, "acme/1") as claim:
            claim.submitting()
            raise RuntimeError("browser died after the click")
    assert ac.load_ledger(path)["acme/1"]["status"] == "pending"
    with pytest.raises(RuntimeError):
        with ac.ledger_claim(path, "acme/2"):
            raise RuntimeError("upload failed before Submit")
    assert "acme/2" not in ac.load_ledger(path)


def test_stale_claim_from_a_crashed_run_is_reclaimable(tmp_path, monkeypatch):
    path = str(tmp_path / "ledger.json")
    ac.record_applied(path, "acme/1", {})                       # make the file exist
    led = ac.load_ledger(path)
    led["acme/2"] = {"status": "claimed", "claimed_at": "2020-01-01T00:00:00+00:00", "token": "dead"}
    led["acme/3"] = {"status": "claimed", "claimed_at": ac._now(), "token": "live"}
    ac._write_ledger(path, led)
    with ac.ledger_claim(path, "acme/2") as stale:
        assert stale
    with ac.ledger_claim(path, "acme/3") as live:
        assert not live
    assert ac.load_ledger(path)["acme/3"]["token"] == "live"      # never touched another's claim


def test_corrupt_ledger_reads_as_empty(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(["not", "a", "dict"]))
    assert ac.load_ledger(str(path)) == {}


def test_profile_field_parsers():
    assert ac.parse_start("2025-06") == {"start_month": "June", "start_year": "2025"}
    assert ac.parse_start("nope") == {}
    assert ac.parse_extra_answers("notice: 2 weeks\nbad\n") == [("notice", "2 weeks")]
    assert ac.split_list("a, b;c\n d") == ["a", "b", "c", "d"]


def test_greenhouse_reexports_stay_compatible():
    """Greenhouse is the first adapter on the shared core; its old names must
    keep resolving to the shared implementations."""
    from src.jobapply.tools import greenhouse_apply_tool as gh
    assert gh.match_option is ac.match_option
    assert gh._years_option is ac.years_option
    assert gh.load_ledger is ac.load_ledger
    assert gh._launch_browser is ac.launch_browser


# ── option matching ───────────────────────────────────────────────────────────

def test_match_option_exact_then_prefix_then_substring_shortest_wins():
    opts = ["National Taiwan University of Science And Technology",
            "National Taiwan University (NTU)", "No", "Not now"]
    assert ac.match_option(opts, "no") == "No"
    assert ac.match_option(["No, I am not", "Not now"], "no") == "No, I am not"
    assert ac.match_option(["I know", "Not now"], "no") is None          # never inside "know"/"now"
    assert ac.match_option(opts, "National Taiwan University") == "National Taiwan University (NTU)"
    assert ac.match_option(opts, "") is None


def test_years_option_ranges_open_ended_and_exact():
    opts = ["Less than 1", "1-3", "4-7", "8 or more"]
    assert ac.years_option(opts, 2) == "1-3"
    assert ac.years_option(opts, 8) == "8 or more"
    assert ac.years_option(["5+ years"], 12) == "5+ years"
    assert ac.years_option(["0", "1", "2"], 1) == "1"
    assert ac.years_option(["0-2", "3-5"], 9) is None
    assert ac.years_option(["Less than 1 year", "1-3 years"], 0) == "Less than 1 year"
    assert ac.years_option(["Less than 1 year", "1-3 years"], 1) == "1-3 years"


def test_amounts_read_thousands_separators_and_k():
    assert ac.amounts("70,000€ - 80,000€") == [70000, 80000]
    assert ac.amounts("70.000 € or 70 000 €") == [70000, 70000]
    assert ac.amounts("40k - 60k") == [40000, 60000]
    assert ac.amounts("3-5 years, 1.5 yrs") == [3, 5, 1.5]


_EUR_RANGES = ["Up to 70,000€", "70,000€ - 80,000€", "80,000€ - 90,000€", "More than 130,000€"]
_EUR_Q = "What's your expected annual compensation (gross, in EUR)?"


def test_pay_answer_maps_onto_the_range_that_contains_it():
    # Regression (everai, live 2026-12-22): "50000" read "More than 130,000€"
    # as "more than 130", so 50,000 picked the top bracket.
    assert ac.to_option("50000", _EUR_RANGES, _EUR_Q) == "Up to 70,000€"
    for answer in ("50,000€", "50,000 EUR per year", "50k EUR", "€50,000 gross / year"):
        assert ac.to_option(answer, _EUR_RANGES, _EUR_Q) == "Up to 70,000€", answer
    assert ac.to_option("75.000 €", _EUR_RANGES, _EUR_Q) == "70,000€ - 80,000€"
    assert ac.to_option("200000", _EUR_RANGES, _EUR_Q) == "More than 130,000€"
    assert ac.to_option("50,000€", ["Less than 40k", "40k - 60k", "60k - 80k"], "Salary") == "40k - 60k"


def test_pay_answer_in_another_currency_or_period_picks_nothing():
    assert ac.to_option("50,000 USD", _EUR_RANGES, _EUR_Q) is None
    assert ac.to_option("1000 USD / month", _EUR_RANGES, _EUR_Q) is None
    assert ac.to_option("4,000€ per month", _EUR_RANGES, _EUR_Q) is None
    # Not a bare amount: a sentence is left to the other rules.
    assert ac.to_option("I expect 50,000€ but am flexible", _EUR_RANGES, _EUR_Q) is None


# ── country / location context ───────────────────────────────────────────────

def test_countries_in_and_job_countries():
    assert ac.countries_in("Are you eligible to work in the US?") == {"united states"}
    assert ac.countries_in("eligible to work for us?") == set()          # "us" the company
    assert ac.job_countries("San Francisco, CA") == {"united states"}
    assert ac.job_countries("Toronto") == {"canada"}
    assert ac.job_countries("Remote - Worldwide") == {"*"}
    assert ac.job_countries("Starbase") == set()


def test_with_job_location_does_not_mutate_profile():
    prof = {"location": "Taipei"}
    out = ac.with_job_location(prof, "London")
    assert out["job_countries"] == {"united kingdom"} and "job_countries" not in prof


# ── rule answers ─────────────────────────────────────────────────────────────

def _rule(label, **over):
    return ac.rule_answer(label, {**PROFILE, **over})


def test_extra_answers_win_over_rules():
    assert _rule("What is your expected salary?", extra_answers=[("salary", "negotiable")]) == "negotiable"


def test_sponsorship_and_authorization_are_answered_independently():
    p = {"authorized_countries": set()}
    assert _rule("Will you now or in the future require visa sponsorship?", **p) == "No"
    assert _rule("Will you require visa sponsorship?", needs_sponsorship=True, **p) == "Yes"
    assert _rule("Are you legally authorized to work in this country?", **p) == "Yes"
    # "authorized … without sponsorship" is an authorization question.
    assert _rule("Are you authorized to work without sponsorship?", needs_sponsorship=True, **p) == "No"


def test_named_country_authorization_uses_authorized_countries():
    assert _rule("Are you authorized to work in Taiwan?") == "Yes"
    assert _rule("Are you authorized to work in the United States?") == "No"
    assert _rule("Will you require sponsorship to work in the United States?") == "Yes"


def test_salary_current_vs_expected_never_mixed():
    assert _rule("What is your expected salary?") == "70000 SGD / year"
    assert _rule("What is your current salary?") is None                 # unset → not the expectation
    assert _rule("Last drawn salary", current_salary="60000") == "60000"


def test_misc_rules():
    assert _rule("Have you ever worked at Acme before?") == "No"
    assert _rule("Were you referred by an employee?") == "No"
    assert _rule("How did you hear about this job?") == "__source__"
    assert _rule("How many years of experience do you have?") == "4"
    assert _rule("Preferred name") == "Ada"
    assert _rule("Full legal name") == "Ada Lovelace"
    assert _rule("I acknowledge the privacy notice") == "__agree__"
    assert _rule("Have you ever been convicted of a criminal offence?") == "No"
    assert _rule("Have you ever been convicted of a criminal offence?", has_criminal_record=True) == "Yes"
    assert _rule("Tell us about a time you failed") is None


def test_location_text_questions_split_the_profile_location():
    assert _rule("City") == "Taipei"
    assert _rule("Country") == "Taiwan"
    assert _rule("State") == "Taipei"                                     # no state: first division
    assert _rule("State", location="San Francisco, CA") == "CA"
    assert _rule("Country", location="San Francisco, CA") == "United States"
    assert _rule("Are you located in Singapore?") == "No"
    assert _rule("Are you located in Taiwan?") == "Yes"


def test_spoken_language_yes_no_only_for_yes_no_phrasing():
    assert _rule("Can you speak Chinese fluently?") == "Yes"
    assert _rule("Can you speak Japanese fluently?") == "No"
    assert _rule("Describe your English language skills") is None


# ── mapping answers onto options ─────────────────────────────────────────────

def test_to_option_special_answers():
    assert ac.to_option("__agree__", ["No", "I agree"]) == "I agree"
    assert ac.to_option("__source__", ["LinkedIn", "Company website", "Other"]) == "Company website"
    assert ac.to_option("__source__", ["Referral", "Other"]) == "Other"
    assert ac.to_option("No", ["I currently work at X", "I have never worked at X"]) == "I have never worked at X"
    assert ac.to_option("No", ["Citizen", "PR", "Others"]) == "Others"
    assert ac.to_option("Taipei, Taiwan", ["Japan", "Taiwan"]) == "Taiwan"
    assert ac.to_option("5 years", ["0-2 years", "3-5 years"]) == "3-5 years"


def test_programming_options_never_guess_a_level():
    plain = ["Python", "Java", "JavaScript"]
    assert ac.to_options(["Java"], plain, "Which programming languages do you know?") == ["Java"]
    leveled = ["Java Beginner", "Java Advanced", "Python Advanced"]
    label = "Which programming languages are you proficient in?"
    assert ac.to_options(["Java", "Python: Advanced"], leveled, label) == ["Python Advanced"]


def test_text_answers_render_special_values():
    q = Question("s", "How did you hear about us?", "text", required=True)
    assert ac.answer_question(q, PROFILE)["value"] == "Company careers page"
    consent = Question("c", "I acknowledge the terms", "text")
    assert ac.answer_question(consent, PROFILE) is None                   # a text box is no checkbox
    langs = Question("l", "Which languages do you speak?", "text")
    assert ac.answer_question(langs, PROFILE)["value"] == "English, Chinese"


def test_misleading_extra_answer_falls_back_to_rules_for_selects():
    q = Question("q", "Will you require sponsorship in the country where you currently reside?",
                 "select", required=True, options=["Yes", "No"])
    prof = {**PROFILE, "extra_answers": [("currently reside", "Taiwan")]}
    assert ac.answer_question(q, prof)["value"] == "No"


def test_question_options_default_is_not_shared():
    a, b = Question("a", "A", "select"), Question("b", "B", "select")
    a.options.append("x")
    assert b.options == []


# ── threading / browser helpers ──────────────────────────────────────────────

async def test_off_loop_moves_calls_off_a_running_event_loop():
    import asyncio
    import threading

    def where():
        try:
            asyncio.get_running_loop()
            return "loop"
        except RuntimeError:
            return threading.current_thread().name

    assert ac.off_loop(where) != "loop"
    assert ac.off_loop(lambda a, b: a + b, 2, 3) == 5


def test_off_loop_is_direct_without_a_loop():
    import threading
    assert ac.off_loop(lambda: threading.current_thread()) is threading.current_thread()


class _Loc:
    def __init__(self, n=1, visible=True, boom=False):
        self.n, self.visible, self.boom = n, visible, boom
        self.first = self

    def count(self):
        if self.boom:
            raise RuntimeError("detached")
        return self.n

    def is_visible(self):
        return self.visible


class _Page:
    def __init__(self, locs, texts=()):
        self.locs, self.texts = locs, set(texts)

    def locator(self, sel):
        return self.locs.get(sel, _Loc(0))

    def get_by_text(self, txt, exact=False):
        return _Loc(1, visible=txt in self.texts)


def test_first_visible_skips_missing_hidden_and_erroring_selectors():
    page = _Page({"a": _Loc(boom=True), "b": _Loc(visible=False), "c": _Loc()})
    assert ac.first_visible(page, ["a", "b", "missing", "c"]) is page.locs["c"]
    assert ac.first_visible(page, ["a", "b"]) is None


def test_visible_text_returns_the_first_shown_text():
    page = _Page({}, texts={"Thank you for applying"})
    assert ac.visible_text(page, ("Application submitted", "Thank you for applying")) == "Thank you for applying"
    assert ac.visible_text(page, ("nope",)) is None


def test_launch_browser_falls_back_to_bundled_chromium():
    calls = []

    class Chromium:
        def launch(self, **kw):
            calls.append(kw)
            if kw.get("channel") == "chrome":
                raise RuntimeError("Chrome not installed")
            return "browser"

    pw = type("PW", (), {"chromium": Chromium()})()
    assert ac.launch_browser(pw, headless=True) == "browser"
    assert calls[0]["channel"] == "chrome" and "channel" not in calls[1]
    assert calls[1]["args"] == ac.STEALTH_ARGS and calls[1]["headless"] is True


@pytest.mark.parametrize("label", [
    "Have you signed an agreement with a current/previous employer containing a provision related to non-competition?",
    "Did you enter into a non-disclosure agreement with your current employer?",
    "Are you bound by any agreement that restricts your employment?",
    "Have you ever agreed to an arbitration clause with a previous employer?",
])
def test_factual_agreement_questions_are_not_consent(label):
    """Found in the Workday e2e: 'Have you signed an agreement…' was answered
    'Yes' by the consent rule. It's a fact about the candidate, never assumed."""
    assert ac.rule_answer(label, PROFILE) is None
    q = Question("q", label, "select", required=True, options=["Yes", "No"])
    assert ac.answer_question(q, PROFILE) is None


@pytest.mark.parametrize("label", [
    "I acknowledge the privacy notice", "Applicant Arbitration Agreement Acknowledgement",
    "I certify that the information provided is true", "Do you consent to the processing of your data?",
])
def test_real_consent_boxes_still_agree(label):
    assert ac.rule_answer(label, PROFILE) == "__agree__"


@pytest.mark.parametrize("label,years,answer", [
    ("Do you have seven (7) years of full-stack or embedded device software development?", 5, "No"),
    ("Do you have 7 years of professional software development experience?", 8, "Yes"),
    ("Do you have at least 3 years of experience with AWS?", 2, "No"),
])
def test_do_you_have_n_years_compares_with_the_profile(label, years, answer):
    """Found in the Workday e2e (3M asks 'seven (7) years'): answered truthfully
    from the profile's years instead of being left unanswered."""
    assert ac.rule_answer(label, {**PROFILE, "years": years}) == answer
    q = Question("q", label, "select", required=True, options=["Yes", "No"])
    assert ac.answer_question(q, {**PROFILE, "years": years})["value"] == answer


@pytest.mark.parametrize("label,years", [
    # The profile has total years only. Enough of them says nothing about one
    # skill (Experian, live: "8-12 years" of C# would have been sent).
    ("Do you have seven (7) years of full-stack or embedded device software development?", 8),
    ("Do you have 5+ years of Python experience?", 5),
    ("Do you possess ten years or more of experience leading teams?", 12),
    ("How many years of experience with C# do you have?", 10),
    ("How many years have you used SQL?", 10),
    ("How many years of experience do you have in .NET development, including building REST APIs?", 10),
])
def test_years_of_one_skill_are_never_taken_from_the_total(label, years):
    assert ac.rule_answer(label, {**PROFILE, "years": years}) is None


def test_years_of_general_software_work_are_the_total():
    p = {**PROFILE, "years": 10}
    assert ac.rule_answer("How many years of Software Engineering/Product Development experience "
                          "do you have?", p) == "10"


def test_citizenship_is_never_read_from_a_visa_remark():
    """Western Digital, live: the question's "(…temporary U.S. visa, check No)"
    made the sponsorship rule answer "No"."""
    p = {**PROFILE, "authorized_countries": {"united states"}, "job_country": "United States"}
    assert ac.rule_answer("Are you a citizen of the U.S., a lawful permanent resident of the U.S., or a "
                          "non-U.S. citizen who is in the U.S. as an asylee or a refugee? (if you only hold "
                          "a temporary work/travel/student U.S. visa, please check No)", p) is None


def test_an_agreement_restricting_your_right_to_work_is_not_authorization():
    """Western Digital, live: "right to work" made it a work-authorization "Yes"."""
    assert ac.rule_answer("Are you currently party to any employment, consulting or personal services "
                          "agreement that (i) restricts your right to terminate such agreements or (ii) "
                          "restricts your right to work for WD immediately upon hire?", PROFILE) is None


def test_prior_employment_by_the_companys_initials():
    wd = {**PROFILE, "job_company": "Western Digital"}
    assert ac.rule_answer("Have you ever been employed by WD or any of its subsidiaries?", wd) == "No"
    assert ac.rule_answer("Have you ever been employed by IBM?", wd) is None


def test_how_did_you_first_hear():
    assert ac.rule_answer("How did you first hear about the position you applied for?", PROFILE) == "__source__"


def test_how_many_years_still_returns_the_number():
    assert ac.rule_answer("How many years of experience do you have?", {**PROFILE, "years": 4}) == "4"


def test_required_sex_question_declines():
    """Found in the Workday e2e: 3M asks 'Please select your sex.' — a voluntary
    self-identification question, answered only with the decline option."""
    q = Question("q", "Please select your sex.", "select", required=True,
                 options=["Female", "Male", "I do not wish to answer"])
    assert ac.answer_question(q, PROFILE)["value"] == "I do not wish to answer"
    q = Question("q", "Essex office location", "select", required=True, options=["Yes", "No"])
    assert ac.answer_question(q, PROFILE) is None                        # 'sex' only as a word


@pytest.mark.parametrize("decline", ["Not declared", "Undeclared", "I choose not to disclose",
                                     "I'd rather not say", "Not specified", "Preferred not to Answer"])
def test_decline_option_wordings(decline):
    assert ac.decline_option(["Female", "Male", decline]) == decline
    assert ac.decline_option(["Female", "Male"]) is None


def test_prior_employment_is_about_the_hiring_company_only():
    at = {"job_company": "figma"}
    assert ac.rule_answer("Have you ever worked for Figma before?", at) == "No"
    assert ac.rule_answer("Have you ever worked for us before?", at) == "No"
    assert ac.rule_answer("Are you a former employee?", at) == "No"
    # Another employer is a fact about the person: never guessed.
    assert ac.rule_answer("Have you ever been employed by PricewaterhouseCoopers?", at) is None
    assert ac.rule_answer("Have you ever worked for Epic Systems in the past?", at) is None
    # Never a prefix match: "a state government" is not "acme" (PR review).
    acme = {"job_company": "acme"}
    assert ac.rule_answer("Have you ever been employed by a State government?", acme) is None
    assert ac.rule_answer("Have you ever worked for Armanino before?", {"job_company": "arm"}) is None
    assert ac.rule_answer("Have you previously worked for Acme's subsidiaries?", acme) == "No"
    # A leading determiner isn't the name (Micron, Workday, live 2026-11-21).
    micron = {"job_company": "micron"}
    assert ac.rule_answer("Have you previously been employed by any Micron company?", micron) == "No"
    assert ac.rule_answer("Have you ever worked for the Micron group?", micron) == "No"
    assert ac.rule_answer("Have you previously been employed by any Epic Systems company?", micron) is None
    assert ac.rule_answer("Have you ever worked for Metropolitan Hospital before?",
                          {"job_company": "metropolitan-hospital"}) == "No"
    # Without the job's company (legacy callers) the old answer stands.
    assert ac.rule_answer("Have you ever worked at Acme before?", {}) == "No"


def test_with_job_location_attaches_the_company():
    p = ac.with_job_location({}, None, "3m")
    assert p == {"job_company": "3m"}
    assert ac.with_job_location({}, None) == {}


def test_have_you_agreed_to_the_terms_is_consent():
    # PR review: "agreed to" is the wording of consent boxes, not of a factual question.
    assert ac.rule_answer("Have you read and agreed to the terms and conditions?", {}) == "__agree__"
    assert ac.rule_answer("Have you signed an agreement containing a non-compete?", {}) != "__agree__"


def test_explicit_extra_answers_survive_the_yes_no_guard():
    """PR #122 review: the guard drops only INFERRED Yes/No on non yes/no text
    questions; the user's own Extra Answer is kept."""
    label = "Please confirm your willingness to relocate"
    mine = {"extra_answers": [("willingness to relocate", "Yes")]}
    assert ac.answer_question(ac.Question("k", label, "text", True, []), mine)["value"] == "Yes"
    inferred = {"authorized_countries": {"netherlands"}}
    assert ac.answer_question(ac.Question(
        "k", "If you selected valid work permit, please specify which type", "text", False, []), inferred) is None


def test_availability_after_an_offer_is_the_notice_period():
    """Micron (Workday), live 2026-11-21: the options are "Within 1 month after
    offer acceptance", …; a notice period that maps onto none stays unanswered."""
    q = "When would you be available if an offer was accepted?"
    opts = ["Immediately after offer acceptance", "Within 1 month after offer acceptance",
            "Within 2 months after offer acceptance", "More than 2 months after offer acceptance"]
    assert ac.rule_answer(q, {"notice_period": "1 month"}) == "1 month"
    assert ac.rule_answer(q, {}) is None
    ans = ac.answer_question(ac.Question(q, q, "select", True, opts), {"notice_period": "1 month"}, None)
    assert ans["value"] == "Within 1 month after offer acceptance"


@pytest.mark.parametrize("label", [
    "Were you referred by an employee?", "Referral source",
    "Are you referred to this job by a Micron employee?",   # Micron (Workday), live 2026-11-21
])
def test_referral_questions_answer_no(label):
    assert ac.rule_answer(label, {}) == "No"


def test_saved_default_answers_apply_after_the_runs_own(tmp_path, monkeypatch):
    f = tmp_path / "default_answers.txt"
    f.write_text("# personal facts\nbonded: No\nacademic ranking: 11%-20%\n\nno colon line\n")
    monkeypatch.setenv("ATS_DEFAULT_ANSWERS_FILE", str(f))
    p = ac.build_profile(first_name="A", last_name="B", email="a@b.c", extra_answers="bonded: Yes, TWD 1")
    assert p["extra_answers"] == [("bonded", "Yes, TWD 1"), ("bonded", "No"), ("academic ranking", "11%-20%")]
    assert ac.rule_answer("Are you bonded by your current company/school?", p) == "Yes, TWD 1"
    q = "Please select your academic ranking:"
    ans = ac.answer_question(ac.Question(q, q, "select", True, ["Top 10%", "11%-20%", "21%-50%"]), p, None)
    assert ans["value"] == "11%-20%"
    monkeypatch.setenv("ATS_DEFAULT_ANSWERS_FILE", str(tmp_path / "missing.txt"))
    assert ac.default_answers() == []


def test_existing_employee_of_the_hiring_company():
    """HP (Workday), live 2026-11-23."""
    q = ("To help us understand your preferences related to personal data and uses for future "
         "recruitment processes, are you an existing HP employee?")
    me = {**PROFILE, "job_company": "hp", "employment": {"company": "Self-employed"}}
    assert ac.rule_answer(q, me) == "No"
    # Without a known current employer, or when it IS the company: never guessed.
    assert ac.rule_answer(q, {**PROFILE, "job_company": "hp", "employment": {}}) is None
    assert ac.rule_answer(q, {**me, "employment": {"company": "HP"}}) is None


@pytest.mark.parametrize("company,aliases,options,expected", [
    # Cadence (Workday), live: second level of "Job Board/Social Media Web Site".
    ("cadence", (), ["104 portal", "51job", "Bizreach", "Cadence.com", "DICE", "Facebook"], "Cadence.com"),
    ("amat", ("Applied Materials",), ["I currently work at/for Applied Materials",
                                      "Applied Materials Corporate Website", "Staffing Agency"],
     "Applied Materials Corporate Website"),
    ("amat", ("Applied Materials",), ["I currently work at/for Applied Materials", "Staffing Agency"], None),
    ("cadence", (), ["Agency", "Employee Referral", "Job Fair"], None),
])
def test_company_site_option(company, aliases, options, expected):
    p = ac.with_job_location(PROFILE, None, company, aliases=aliases)
    assert ac.company_site_option(options, p) == expected
    q = "How Did You Hear About Us?"
    if expected:
        assert ac.answer_question(Question(q, q, "select", True, options), p)["value"] == expected


def test_prior_employment_directly_employed_or_contracted():
    """Intel (Workday), live 2026-11-23."""
    q = ("Are you currently or have you previously been directly employed, accepted an offer, "
         "or contracted with Intel or an Intel subsidiary?")
    assert ac.rule_answer(q, {**PROFILE, "job_company": "intel"}) == "No"
    assert ac.rule_answer(q.replace("Intel", "Acme"), {**PROFILE, "job_company": "intel"}) is None


def test_a_sponsorship_question_with_a_residency_note_is_still_sponsorship():
    """Intel (Workday), live: its sponsorship question notes student visas and
    permanent residents; the citizenship guard must not swallow it."""
    p = {**PROFILE, "authorized_countries": {"united states"}, "job_countries": {"united states"},
         "needs_sponsorship": True}
    q = ("Do you now, or in the future, require Intel to sponsor you for a visa to work in the United "
         "States? NOTE: Individuals with work authorization issued pursuant to their student visa "
         "(e.g., F-1, J-1, M-1) or currently a lawful permanent resident should answer accordingly.")
    assert ac.rule_answer(q, p) == "Yes"


def test_intel_sponsorship_with_a_permanent_resident_note():
    """Intel, live 2026-11-23: "…Intel filing employment-based visa and permanent
    resident applications…" made the citizenship rule answer "No" (no
    sponsorship needed) for a candidate not authorized in the U.S."""
    q = ("11)* Do you now, or in the future, require Intel to sponsor you for a visa to work in the "
         "United States? NOTE: … Intel immigration sponsorship refers to Intel filing employment-based "
         "visa and permanent resident applications on behalf of the employee in order for the "
         "individual to have the legal right to work in the U.S.")
    p = ac.with_job_location({**PROFILE, "authorized_countries": {"taiwan"}}, "United States", "intel")
    assert ac.rule_answer(q, p) == "Yes"
    p_us = ac.with_job_location({**PROFILE, "authorized_countries": {"united states"}}, "United States", "intel")
    assert ac.rule_answer(q, p_us) == "No"


def test_sponsorship_note_about_a_current_employer_is_not_the_employer_question():
    """Intel, live 2026-11-24: "…work visas specific to their current employer…"
    made the current-employer rule answer "Self-employed"."""
    q = ("11)* Do you now, or in the future, require Intel to sponsor you for a visa to work in the "
         "United States? NOTE: Individuals … currently on work visas specific to their current "
         "employer (e.g., H-1B, O-1, TN, H-1B1, E-3), should answer “Yes”.")
    p = ac.with_job_location(ac.build_profile(first_name="A", last_name="B", email="a@b.c",
                                              authorized_countries="Taiwan", current_company="Self-employed"),
                             "United States", "intel")
    assert ac.rule_answer(q, p) == "Yes"
    assert ac.rule_answer("Who is your current employer?", p) == "Self-employed"


def test_a_visa_history_question_is_not_sponsorship():
    """Intel, live 2026-11-24: "Are you now, or have you in the past, been on a
    J-1 or J-2 exchange visitor visa?" got the sponsorship answer ("Yes")."""
    p = ac.with_job_location({**PROFILE, "authorized_countries": {"taiwan"}}, "United States", "intel")
    q = "11a)* Are you now, or have you in the past, been on a J-1 or J-2 exchange visitor visa?"
    assert ac.rule_answer(q, p) is None


@pytest.mark.parametrize("company,options,expected", [
    # Adobe (Workday), live 2026-11-24: "Adobe Source" opens "Adobe.com".
    ("adobe", ["Adobe Source", "Contingent Worker-Specific", "Job Board", "Social Media"], "Adobe Source"),
    ("adobe", ["Adobe.com", "Adobe Career Academy", "Adobe Recruiting Team"], "Adobe.com"),
    # Trend Micro: the generic career site beats a recruiter category.
    ("trendmicro", ["Agency", "Company Career Site", "Job Boards", "Trend Micro Recruiter"], "Company Career Site"),
    ("trend micro", ["Agency", "Job Boards", "Trend Micro Recruiter"], None),
])
def test_source_option_order(company, options, expected):
    p = ac.with_job_location(PROFILE, None, company)
    assert ac.source_option(options, p) == expected


def test_extra_answers_match_the_question_not_its_fine_print():
    """Broadcom, live 2026-11-24: "…For purposes of this question … I-140
    portability…" caught a saved "i-140: No" and answered sponsorship "No"."""
    p = ac.with_job_location({**PROFILE, "authorized_countries": {"taiwan"},
                              "extra_answers": [("i-140", "No")]}, "United States", "broadcom")
    q = ("Will you now or in the future require support or sponsorship for an immigration-related "
         "employment benefit? For purposes of this question “support or sponsorship …” means an H-1B "
         "visa petition, … (also known as I-140 portability …).")
    assert ac.rule_answer(q, p) == "Yes"
    assert ac.rule_answer("Was your I-140 approved more than 180 days ago?", p) == "No"


def test_previous_employee_of_the_hiring_company():
    """PayPal (Workday), live 2026-11-24."""
    q = "Are you a previous Employee of PayPal or any of its subsidiaries?"
    assert ac.rule_answer(q, {**PROFILE, "job_company": "paypal"}) == "No"
    assert ac.rule_answer(q.replace("PayPal", "eBay"), {**PROFILE, "job_company": "paypal"}) is None


@pytest.mark.parametrize("company,options,expected", [
    ("paypal", ["Contract Conversion", "Networking", "PayPal Career site"], "PayPal Career site"),   # PayPal, live
    ("paypal", ["Direct Source Candidates", "Events", "Job Board", "Social Media"], None),          # categories: explored
    ("trendmicro", ["Company Career Site"], "Company Career Site"),
    ("amat", ["I currently work at/for Applied Materials", "Job Fair"], None),
])
def test_company_source_option(company, options, expected):
    assert ac.company_source_option(options, ac.with_job_location(PROFILE, None, company)) == expected


def test_prior_employment_or_otherwise_engaged():
    asana = {"job_company": "Asana"}
    q = ("Have you been employed, or otherwise engaged, by {} in the past? "
         '(Previous independent contractors, select "Yes.")')
    assert ac.rule_answer(q.format("an Asana entity"), asana) == "No"
    assert ac.rule_answer("Have you ever been employed or engaged by Asana?", asana) == "No"
    assert ac.rule_answer(q.format("Epic Systems"), asana) is None      # someone else: never guessed


def test_prior_employment_with_a_comma():
    """Capital One (Workday), live 2026-11-24."""
    q = ("Do you currently, or have you previously, worked at Capital One or a company acquired by "
         "Capital One as an employee, contractor, consultant, or temp?")
    assert ac.rule_answer(q, {**PROFILE, "job_company": "capitalone"}) == "No"


def test_applied_before_comes_from_the_ledger():
    """Micron, live 2026-11-24: a saved "applied on any previous occasions: No"
    was written before the first Micron application; the second one is "Yes"."""
    q = "Have you applied on any previous occasions for employment in any capacity with Micron?"
    p = ac.with_job_location({**PROFILE, "extra_answers": [("applied on any previous occasions", "No")],
                              "applied_companies": {"micron"}}, None, "micron", aliases=("Micron Technology",))
    assert ac.rule_answer(q, p) == "Yes"
    other = ac.with_job_location({**p, "applied_companies": {"hp"}}, None, "micron")
    assert ac.rule_answer(q, other) == "No"                 # never applied there: the saved answer


def test_ledger_entry_blocks():
    assert ac.ledger_entry_blocks({"status": "applied"})
    assert ac.ledger_entry_blocks({"status": "pending"})
    assert ac.ledger_entry_blocks(True)                                    # legacy entry
    assert ac.ledger_entry_blocks({"status": "claimed", "claimed_at": ac._now()})
    assert not ac.ledger_entry_blocks({"status": "claimed", "claimed_at": "2020-01-01T00:00:00+00:00"})


def test_dry_run_claim_never_touches_the_ledger(tmp_path):
    path = str(tmp_path / "ledger.json")
    with ac.ledger_claim(path, "acme/1", {}, dry_run=True) as claim:
        assert claim and claim.submitting()
        with ac.ledger_claim(path, "acme/1") as real:           # a concurrent real run
            assert real                                          # is not blocked
    assert not (tmp_path / "ledger.json").exists() or "acme/1" not in ac.load_ledger(path)


def test_submitting_refuses_after_the_claim_went_stale_and_was_retaken(tmp_path):
    path = str(tmp_path / "ledger.json")
    with ac.ledger_claim(path, "acme/1") as stalled:
        led = ac.load_ledger(path)                               # 30+ min pass…
        led["acme/1"]["claimed_at"] = "2020-01-01T00:00:00+00:00"
        ac._write_ledger(path, led)
        with ac.ledger_claim(path, "acme/1") as other:          # …another run takes it
            assert other and other.submitting()
            assert stalled.submitting() is False                 # we must not click Submit
        assert ac.load_ledger(path)["acme/1"]["token"] == other.token
    assert ac.load_ledger(path)["acme/1"]["status"] == "pending"  # other's entry survives


def test_submitting_twice_keeps_ownership(tmp_path):
    path = str(tmp_path / "ledger.json")
    with ac.ledger_claim(path, "acme/1") as claim:
        assert claim.submitting() and claim.submitting()        # re-assert after unconfirmed
    assert ac.load_ledger(path)["acme/1"]["status"] == "pending"


# ── job type / remote scope (board listings) ────────────────────────────────

@pytest.mark.parametrize("label, types", [
    # Himalayas / Jobicy / Remotive / Seek, as returned live (Dec 2026)
    ("Full Time", ["full_time"]), ("Part Time", ["part_time"]), ("Contractor", ["contract"]),
    ("Temporary", ["temporary"]), ("Intern", ["internship"]), ("Volunteer", ["other"]),
    ("Other", ["other"]), ("full-time", ["full_time"]), ("part-time", ["part_time"]),
    ("contract", ["contract"]), ("freelance", ["freelance"]), ("internship", ["internship"]),
    ("full_time", ["full_time"]), ("Contract/Temp", ["contract", "temporary"]),
    ("Casual/Vacation", ["part_time"]),
    # Arbeitnow's free-text labels (EN / DE / FR)
    ("fulltime permanent", ["full_time"]), ("Full Time - Permanent", ["full_time"]),
    ("Perm - Full-time", ["full_time"]), ("Employee / Full-Time", ["full_time"]),
    ("fulltime fixed term", ["full_time", "contract"]),
    ("parttime fixed term", ["part_time", "contract"]), ("parttime permanent", ["part_time"]),
    ("Unbefristeter arbeitsvertrag", ["full_time"]),
    ("Indefinite contract (unbefristeter arbeitsvertrag)", ["full_time"]),
    ("Cdi - contrat à durée indéterminée", ["full_time"]), ("befristet", ["contract"]),
    ("Werkstudent", ["part_time"]), ("working student", ["part_time"]),
    ("Selbstständiger / freelancer", ["freelance"]), ("apprenticeship", ["internship"]),
    # seniority-only labels say nothing about the type
    ("Experienced", []), ("berufserfahren", []), ("Mid", []), ("Student college", []), ("teamleitung", []),
])
def test_board_job_type_labels_normalise(label, types):
    assert ac.normalize_job_types([label]) == types


@pytest.mark.parametrize("title, types", [
    ("Inside Sales Contractor", ["contract"]),               # Remotive labelled this full_time
    ("Backend Engineer (Contract)", ["contract"]),
    ("Technical Support Engineer Contract", ["contract"]),
    ("Senior Engineer | Contract | Remote", ["contract"]),
    ("Contract Manager", []),                                # the job is managing contracts
    ("Fractional CTO - Part-time", ["part_time"]),
    ("Freelance Designer", ["freelance"]),
    ("Software Engineering Intern", ["internship"]),
    ("Internal Tools Engineer", []),
])
def test_title_words_add_a_job_type(title, types):
    assert ac.normalize_job_types([], title) == types


def test_labels_and_title_combine_in_canonical_order():
    assert ac.normalize_job_types(["Full Time", "Experienced"], "Data Engineer (Contract)") == [
        "full_time", "contract"]
    assert ac.normalize_job_types(None) == []


def test_parse_employment_types_accepts_shorthand_and_reports_the_rest():
    assert ac.parse_employment_types("contract, Part-time, FT, freelancer, gig, xyz") == (
        ["contract", "part_time", "full_time", "freelance"], ["xyz"])
    assert ac.parse_employment_types("") == ([], [])


@pytest.mark.parametrize("scope, wanted, ok", [
    (["Worldwide"], ["taiwan"], True), (["Anywhere in the World"], ["asia"], True),
    ([], ["asia"], True),                                    # not stated: kept
    (["APAC"], ["asia"], True), (["Asia-Pacific"], ["asia"], True),
    (["EMEA"], ["europe"], True), (["EU"], ["europe"], True),
    (["USA", "Canada"], ["asia", "taiwan"], False),
    (["Russia"], ["us"], False),                             # whole words only
    (["United States"], ["us"], True), (["Taiwan", "Japan"], ["taiwan"], True),
    (["Philippines"], ["asia"], False),                      # no per-country presets
    # Regions are not "anywhere" (live scope strings, Dec 2026)
    (["Asia"], ["europe"], False), (["APAC"], ["latam"], False), (["Asia Only"], ["americas"], False),
    (["Europe Only"], ["asia"], False), (["LATAM"], ["europe"], False),
    (["Asia Only"], ["asia"], True), (["Latin America & the Caribbean"], ["latam"], True),
    (["European timezones"], ["europe"], True),
    (["USA"], [], True),                                     # no filter
])
def test_scope_matches(scope, wanted, ok):
    assert ac.scope_matches(scope, wanted) is ok


def test_listing_filter_reject_reasons():
    f = ac.ListingFilter(["contract"], ["asia"])
    assert f.active and ac.NO_FILTER.active is False
    assert f.reject(["contract"], ["APAC"]) == ""
    assert f.reject(["full_time"], ["APAC"]) == "type"
    assert f.reject([], ["APAC"]) == ""                       # unknown type kept by default
    assert ac.ListingFilter(["contract"], include_unknown_type=False).reject([], []) == "type"
    assert f.reject(["contract"], ["USA"]) == "scope"
    assert f.reject(["contract"], [], onsite=True) == "scope"  # onsite is never remote
    assert ac.ListingFilter(["contract"]).reject(["contract"], [], onsite=True) == ""


# --- Live 2026-12-22 dry run (remote boards): residence / location / basis ---

def _sel(label, options, profile):
    a = ac.answer_question(Question("q", label, "select", required=True, options=options), profile)
    return a and a["value"]


US_JOB = ac.with_job_location({**PROFILE, "needs_sponsorship": True}, "Remote (United States)")


@pytest.mark.parametrize("label", [
    "Are you currently eligible to work in your country of residence?",
    "Are you legally authorized to work in the country you reside?",
])
def test_residence_authorization_is_judged_where_you_live(label):
    # Grafana / Okta: a Taiwan citizen living in Taiwan was answered "No".
    assert _sel(label, ["Yes", "No"], US_JOB) == "Yes"


def test_residence_sponsorship_is_no_when_authorized_where_you_live():
    # Grafana: "…sponsorship to continue working in your country of residence?"
    q = "Do you now or in the future require visa sponsorship to continue working in your country of residence?"
    assert _sel(q, ["Yes", "No"], US_JOB) == "No"
    # GitLab: "No" — not "Yes, EU Blue Card".
    q = "Will you now or in the future require sponsorship for a visa to remain in your current location?"
    assert _sel(q, ["No", "Yes, Netherlands Highly Skilled Migrant Visa", "Yes, EU Blue Card"], US_JOB) == "No"
    # The job's own country still needs sponsorship.
    q = "Will you now or at any point in the future require visa sponsorship to work in the United States?"
    assert _sel(q, ["Yes", "No"], US_JOB) == "Yes"


ENVERITAS_Q = ("Work eligibility is extremely important. Are you legally eligible to work in the country "
               "where you’re planning to work from? (For hires inside the United States, we are not able "
               "to sponsor visas. For hires outside the United States, we work with a global employer.)")


@pytest.mark.parametrize("location", ["Global - Remote Work", "Remote (United States)", "Remote, Taiwan"])
def test_country_named_only_in_fine_print_is_not_the_question(location):
    # Enveritas: the United States named in the parenthetical made it "No".
    prof = ac.with_job_location({**PROFILE, "needs_sponsorship": True}, location)
    assert _sel(ENVERITAS_Q, ["Yes", "No"], prof) == "Yes"


def test_country_named_in_the_question_itself_still_counts():
    q = "Are you legally authorized to work in the United States (without sponsorship)?"
    assert _sel(q, ["Yes", "No"], US_JOB) == "No"
    # Only in a parenthetical, and not a residence question: still judged on it.
    q = "Are you legally authorized to work in the country of this role (United States)?"
    assert _sel(q, ["Yes", "No"], US_JOB) == "No"
    # "(without sponsorship)" qualifies the question: an F-1 student living in
    # the U.S. is authorized now but not without sponsorship.
    f1 = ac.with_job_location({**PROFILE, "authorized_countries": {"united states"}, "location": "Austin, TX, United States",
                               "needs_sponsorship": True}, "Austin, TX, United States")
    q = "Are you authorized to work in the country where you're planning to work from (without visa sponsorship)?"
    assert _sel(q, ["Yes", "No"], f1) == "No"


# Found before submitting on Ashby, 2027-01-02: each of these got a false statement.
UK_JOB = ac.with_job_location({**PROFILE, "location": "Taipei, Taiwan", "needs_sponsorship": True,
                               "authorized_countries": {"taiwan"}, "citizen_countries": {"taiwan"}}, "London, UK")


def test_us_person_question_never_claims_another_citizenship():
    q = ("Which of the following best describes your “U.S. person” status?")
    cuba = "I am a citizen of Cuba, Iran, North Korea, or Syria AND I am NOT a U.S. person"
    other = "None of the above; I am a citizen of a different country"
    assert ac.to_option("No", ["I am a U.S. person", cuba, other], q) == other
    assert ac.to_option("No", ["I am a U.S. person", cuba], q) is None


@pytest.mark.parametrize("extra", [[], [("right to work", "I hold no working rights and need a work visa")]])
def test_right_to_work_statements_are_picked_by_what_they_say(extra):
    opts = ["I have the right to work in the country due to my nationality.",
            "I have the right to work in the country based on a valid work permit and do not need a company to "
            "sponsor my visa.",
            "I have the right to work in the country based on a valid work permit which needs to be sponsored.",
            "I do not have the right to work in the country and need visa support."]
    job = {**UK_JOB, "extra_answers": extra}
    assert _sel("Right to work", opts, job) == opts[3]
    assert _sel("Right to work", opts[:3], job) is None  # none of them is true: skip


def test_eligible_and_sponsorship_in_one_question():
    q = ("Are you legally eligible to work in the country where this role is advertised and if so, do you require "
         "visa sponsorship from the Company in order to remain legally eligible to work in this country?")
    opts = ["Yes, I currently have the legal right to work in the country and do not require visa sponsorship.",
            "Yes, I currently have the legal right to work in the country, but I will require visa sponsorship.",
            "No, I am not legally eligible to work in the country and will require visa sponsorship."]
    assert _sel(q, opts, UK_JOB) == opts[2]
    assert _sel(q, opts, ac.with_job_location(UK_JOB, "Taipei, Taiwan")) == opts[0]


def test_having_a_visa_is_not_needing_one():
    assert _sel("Do you have a visa to support your right to work in the UK?", ["Yes", "No"], UK_JOB) == "No"
    assert _sel("Do you need a visa to work in the UK?", ["Yes", "No"], UK_JOB) == "Yes"


def test_saved_sponsorship_answer_is_about_the_job_not_home():
    saved = {**UK_JOB, "extra_answers": [("require sponsorship", "Yes")]}
    home = "Will you now or in the future require sponsorship for a visa to remain in your current location?"
    assert _sel(home, ["Yes", "No"], saved) == "No"
    assert _sel("Will you require sponsorship to work in the UK?", ["Yes", "No"], saved) == "Yes"
    # an answer saved for exactly this question, or a candidate who is no citizen there, still counts
    own = {**saved, "extra_answers": [("visa to remain in your current location", "Yes")]}
    assert _sel(home, ["Yes", "No"], own) == "Yes"
    assert _sel(home, ["Yes", "No"], {**saved, "citizen_countries": set()}) == "Yes"


@pytest.mark.parametrize("label", [
    "In 2-3 lines, tell us about your experience: what you built, what language you used, and what you owned.",
    "Tell us about the hardest production issue you've debugged. What was the root cause, and how did you find it?",
    "In a paragraph, how would you build our index? Include where each part would live: RAM, SSD or object storage.",
    "Tell us about the most painful on-call workflow you’ve personally experienced.",
])
def test_an_essay_prompt_never_gets_a_one_word_rule_answer(label):
    job = {**UK_JOB, "languages": "English, Chinese", "extra_answers": [("on-call", "Yes")]}
    assert ac.answer_question(Question("q", label, "text", True, []), job) is None
    written = {**job, "extra_answers": [(label.split(",")[0].lower(), "I rebuilt the alert routing.")]}
    assert ac.answer_question(Question("q", label, "text", True, []), written)["value"] == "I rebuilt the alert routing."


def test_basis_of_right_to_work_picks_the_sponsorship_statement():
    # BeyondTrust: "No" fuzzy-matched "…work permit NOT requiring sponsorship".
    opts = ["I have the right to work in the country of employment on a permanent basis",
            "I have or will obtain a work permit not requiring sponsorship/immigration support from BeyondTrust",
            "I will require sponsorship or other immigration support to obtain the right to work in the country of employment"]
    q = "Please confirm the basis of your right to work in the country of employment:"
    assert _sel(q, opts, US_JOB) == opts[2]
    # Without a sponsorship statement it is skipped, never guessed.
    assert _sel(q, opts[:2], US_JOB) is None


def test_located_in_the_jobs_location_is_a_fact_no_extra_answer_overrides():
    # CircleCI: a "willing to work: Yes" keyword answer claimed "Yes".
    p = {**US_JOB, "extra_answers": [("willing to work", "Yes")]}
    q = "Are you located in and willing to work in the location where the job is posted? (Remote, US/UK/CAN)"
    assert _sel(q, ["Yes", "No"], p) == "No"
    assert _sel(q, ["Yes", "No"], ac.with_job_location(p, "Taipei, Taiwan")) == "Yes"


def test_located_or_willing_to_relocate_never_claims_to_live_there():
    # Tailscale: "relocate: Yes" mapped onto "Yes, I live in the US."
    opts = ["Yes, I live in the US.", "No, but I am willing to relocate.", "No, and I am not willing to relocate."]
    q = "Are you located in or willing to relocate to the United States?"
    assert _sel(q, opts, {**US_JOB, "extra_answers": [("relocate", "Yes")]}) == opts[1]
    assert _sel(q, opts, {**US_JOB, "extra_answers": [("relocate", "No")]}) == opts[2]
    assert _sel(q, opts, US_JOB) is None  # unknown willingness: skip, don't guess
    tw = "Are you located in or willing to relocate to Taiwan?"
    assert _sel(tw, ["Yes, I live in Taiwan.", "No, but I am willing to relocate."], US_JOB) == "Yes, I live in Taiwan."


@pytest.mark.parametrize("q", [
    "Are you currently living in France, Spain or Belgium, or willing to relocate ?",
    "Are you based in Germany or open to relocating?",
    "Are you located in, or are you willing to relocate to, Ireland?",
    "Are you located in or willing to relocate to the country for which you are applying?",
])
def test_plain_yes_no_to_living_there_or_relocating(q):
    # Alan, live: "No" for a candidate who is willing to relocate.
    def says(*saved, **over):
        return _sel(q, ["Yes", "No"], {**US_JOB, "extra_answers": list(saved), **over})

    assert says(("relocate", "Yes")) == "Yes"
    assert says(("relocate to the country", "No, but I am willing to relocate.")) == "Yes"
    assert says(("relocate to the country", "No, and I am not willing to relocate.")) is None
    assert says() is None  # unknown willingness: skip, don't guess


def test_plain_yes_no_to_relocating_when_not_willing():
    q = "Are you currently living in France, Spain or Belgium, or willing to relocate?"
    no = {**US_JOB, "extra_answers": [("relocate", "No")]}
    assert _sel(q, ["Yes", "No"], no) == "No"
    assert _sel(q, ["Yes", "No"], {**no, "location": "Madrid, Spain"}) == "Yes"  # lives in one of them


@pytest.mark.parametrize("answer, label, number", [
    ("50,000€", "What are your salary expectations?", "50000"),
    ("50.000 EUR", "Salary", "50000"),
    ("50 000 EUR gross / year", "Annual salary", "50000"),
    ("50k EUR", "Salary", "50000"),
    ("€50,000.00", "Salary", "50000"),
    ("50000", "Salary", "50000"),
    ("7", "Years of experience", "7"),
    ("2 weeks", "Notice period in weeks", "2"),
    ("1.5", "Years with Go", "1.5"),
    ("50,000 - 60,000 EUR", "Salary", None),
    ("50-60k", "Salary", None),
    ("2 weeks", "Notice period in months", None),
    ("50,000 EUR per year", "Monthly salary", None),
    ("50,000 EUR", "Salary in USD", None),
    ("at least 50,000", "Salary", None),
    ("Negotiable", "Salary", None),
    ("", "Salary", None),
])
def test_bare_number_for_digits_only_fields(answer, label, number):
    assert ac.bare_number(answer, label) == number


@pytest.mark.parametrize("location, country", [
    ("Taipei, Taiwan", "Taiwan"), ("San Francisco, CA", "United States"),
    ("San Francisco, CA, United States", "United States"), ("Taipei", ""), ("", ""),
])
def test_home_country(location, country):
    assert ac.home_country(location) == country


def test_relocate_question_naming_no_country_takes_an_exact_saved_option():
    # Tailscale: "…the country for which you are applying" names no country, so
    # the rule can't decide; the candidate's saved option, word for word, can.
    opts = ["Yes, I live in the country for which I am applying.",
            "No, but I am willing to relocate.", "No, and I am not willing to relocate."]
    q = "Are you located in or willing to relocate to the country for which you are applying?"
    saved = {**US_JOB, "extra_answers": [("willing to relocate to the country", opts[1])]}
    assert _sel(q, opts, saved) == opts[1]
    # a plain "Yes" is still never mapped onto "Yes, I live in …"
    assert _sel(q, opts, {**US_JOB, "extra_answers": [("relocate", "Yes")]}) is None
    assert _sel(q, opts, US_JOB) is None


# --- citizen_countries: no sponsorship where the candidate is a citizen ---

SPONSOR_Q = "Will you now or in the future require visa sponsorship for employment?"
SPONSOR_OPTS = ["No - I will not require sponsorship", "Yes - I will require sponsorship",
                "Other (please describe below)"]


def _tw_citizen(location):
    return ac.with_job_location({**PROFILE, "needs_sponsorship": True, "citizen_countries": {"taiwan"}},
                                location)


@pytest.mark.parametrize("location", ["Global - Remote Work", "Remote, Taiwan", "Taipei, Taiwan"])
def test_citizen_needs_no_sponsorship_at_home_or_worldwide_remote(location):
    # Enveritas, live 2026-12-22: "Yes - I will require sponsorship" for a
    # Taiwan citizen on a "Global - Remote Work" job.
    assert _sel(SPONSOR_Q, SPONSOR_OPTS, _tw_citizen(location)) == SPONSOR_OPTS[0]


def test_citizen_still_needs_sponsorship_abroad():
    assert _sel(SPONSOR_Q, SPONSOR_OPTS, _tw_citizen("Remote (United States)")) == SPONSOR_OPTS[1]
    q = "Will you now or in the future require sponsorship to work in the United States?"
    assert _sel(q, ["Yes", "No"], _tw_citizen("Global - Remote Work")) == "Yes"


def test_without_citizen_countries_the_flag_still_decides():
    # An F-1 student is authorized where they live but not a citizen there.
    f1 = ac.with_job_location({**PROFILE, "needs_sponsorship": True}, "Global - Remote Work")
    assert _sel(SPONSOR_Q, SPONSOR_OPTS, f1) == SPONSOR_OPTS[1]


def test_build_profile_reads_citizen_countries():
    p = ac.build_profile(first_name="A", last_name="B", email="a@b.c", citizen_countries="Taiwan")
    assert p["citizen_countries"] == {"taiwan"}
    assert p["authorized_countries"] == {"taiwan"}  # a citizen is authorized there


def test_current_annual_compensation_is_not_the_expectation():
    kw = dict(current_salary="4200 USD / month", salary="90000 SGD")
    assert _rule("Please specify your current annual compensation (in SGD).", **kw) == "4200 USD / month"
    assert _rule("Please indicate your expected annual compensation (in SGD).", **kw) == "90000 SGD"


def test_saved_answer_naming_several_options_ticks_all_of_them():
    from src.jobapply.tools.ats_common import Question, answer_question
    label = "Please select up to 3 programming languages you are familiar with"
    opts = ["Java Beginner", "Java Advanced", "Python Advanced", "JavaScript Advanced"]
    q = Question(label, label, "multiselect", True, opts)
    ask = lambda a: answer_question(q, {"extra_answers": [("up to 3 programming", a)]}, None)  # noqa: E731
    assert ask("Python Advanced, Java Advanced")["value"] == ["Python Advanced", "Java Advanced"]
    got = ask("Python Advanced, Cobol Advanced")
    assert got is None or len(got["value"]) == 1      # one is not on the list: never a partial set


def test_prior_employment_phrasings_seen_live():
    """Wordings that used to reach the LLM / block the job, at the hiring company."""
    def at(company, label):
        return ac.rule_answer(label, {"job_company": company})
    assert at("GitLab", "Have you previously worked at or consulted for GitLab?") == "No"
    assert at("The Clorox Company", "Have you been previously employed by Clorox Company?") == "No"
    assert at("The Trade Desk", "Have you previously worked at The Trade Desk?") == "No"
    assert at("KLA", "Have You Been Previously Employed By KLA? (If you're a current KLA "
                     "employee, please do NOT use this application process.") == "No"
    assert at("Genesys", "Are you a former Genesys employee, intern, or contractor?") == "No"


def test_prior_employment_new_phrasings_stay_about_the_hiring_company():
    acme = {"job_company": "Acme"}
    # Someone else's name, or no name to compare: a fact about the person, never guessed.
    assert ac.rule_answer("Have you previously worked at or consulted for GitLab?", acme) is None
    assert ac.rule_answer("Have you been previously employed by Clorox Company?", acme) is None
    assert ac.rule_answer("Are you a former government employee?", acme) is None
    assert ac.rule_answer("Are you a former government employee?", {}) is None
    assert ac.rule_answer("Are you a former Genesys employee, intern, or contractor?", acme) is None


@pytest.mark.parametrize("options, want", [
    # Rocket Software, live: a part of another group's name is not the saved answer.
    (["Middle Eastern/West Asian (United Kingdom)", "White (United Kingdom)", "Not declared"], "Not declared"),
    (["Asian - Indian", "Asian - Chinese", "Prefer not to say"], "Prefer not to say"),   # which one? never guessed
    (["White or Asian", "White"], None),
    (["White", "Asian (Not Hispanic or Latino)", "Prefer not to say"], "Asian (Not Hispanic or Latino)"),
    (["Asian Indian", "Asian", "Prefer not to say"], "Asian"),
])
def test_a_saved_ethnicity_is_never_matched_to_another_group(options, want):
    profile = {**PROFILE, "extra_answers": [("ethnic", "Asian")]}
    a = ac.answer_question(Question("q", "Select your ethnic group", "select", True, options), profile)
    assert (a and a["value"]) == want


def test_prior_employment_when_the_job_gives_only_the_companys_initials():
    """Lloyds, live: the Workday tenant is "lbg" and the question spells the name out."""
    lbg = {**PROFILE, "job_company": "lbg"}
    q = "Have you previously worked for {}? If yes, further questions will be shown below."
    assert ac.rule_answer(q.format("Lloyds Banking Group"), lbg) == "No"
    assert ac.rule_answer(q.format("Large British Bank"), lbg) is None
    assert ac.rule_answer(q.format("West Dorset"), {**PROFILE, "job_company": "wd"}) is None


@pytest.mark.parametrize("company, label, want", [
    ("Binance", "Have you ever been employed at Binance before?", "Yes"),
    ("Binance", "Have you previously worked for us?", "Yes"),
    ("Binance Ltd", "Are you a former Binance employee?", "Yes"),
    ("Fastly", "Have you ever been employed at Fastly before?", "No"),
    ("Fastly", "Have you ever worked for us before?", "No"),
    ("Fastly", "Have you ever been employed by Binance?", "Yes"),
    # Left in 2022: whether that is inside the period is not ours to say.
    ("Binance", "Have you ever been employed by Binance in the last 12 months?", None),
])
def test_prior_employment_at_a_past_employer(company, label, want):
    profile = ac.build_profile(first_name="A", last_name="B", email="c@d.e",
                               extra_answers="past employers: Binance, Rakuten")
    assert ac.rule_answer(label, {**profile, "job_company": company}) == want


def test_a_relatives_employer_is_not_the_candidates():
    profile = ac.build_profile(first_name="A", last_name="B", email="c@d.e", extra_answers="past employers: Binance")
    label = "Has a family member ever been employed by Binance?"
    assert ac.rule_answer(label, {**profile, "job_company": "Binance"}) != "Yes"


@pytest.mark.parametrize("label, want", [
    ("Which of these languages are you most proficient in: Go, Ruby or Python?", ["Python"]),
    ("Which language do you prefer, Kotlin or Rust?", None),
    ("Which programming languages are you proficient in?", ["Python", "Java"]),
    ("How many years have you used the Java language?", None),
    ("Which languages do you speak?", ["English", "Chinese"]),
])
def test_a_language_question_naming_programming_languages_is_not_about_speech(label, want):
    profile = ac.build_profile(first_name="A", last_name="B", email="c@d.e", languages="English, Chinese",
                               programming_languages="Python, Java")
    assert ac.rule_answer(label, profile) == want


@pytest.mark.parametrize("location, want", [
    ("Bucharest, Bucharest, Romania", {"romania"}), ("Belgrade, Central Serbia, Serbia", {"serbia"}),
    ("Lisbon, Portugal", {"portugal"}), ("Bulgaria; Poland; Romania", {"bulgaria", "poland", "romania"}),
    ("Atlanta, Georgia", {"united states"}), ("Sydney, Australia", {"australia"}),
])
def test_job_countries_across_europe(location, want):
    assert ac.job_countries(location) == want


@pytest.mark.parametrize("location, want", [("Bucharest, Romania", "No"), ("Taipei, Taiwan", "Yes")])
def test_living_in_the_country_of_the_role(location, want):
    profile = ac.build_profile(first_name="A", last_name="B", email="c@d.e", current_location="Taipei, Taiwan")
    label = "Do you currently reside in the country where this role is based?"
    assert ac.rule_answer(label, ac.with_job_location(profile, location)) == want
