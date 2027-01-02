"""SmartRecruiters apply: planning one screening question (no browser).

Question shapes and option wordings are the ones read from a live Wise posting
(Senior Staff Software Engineer, 2026-11-20): TEXT, SELECT (incl. multi-select),
RADIO, LANGUAGES and INFO blocks, with a "prefer not to answer" option on every
diversity question.
"""
import pytest

from src.jobapply.tools import ats_smartrecruiters as sr
from src.jobapply.tools.ats_common import build_profile

PROFILE = build_profile(first_name="Ada", last_name="Lovelace", email="ada@example.com",
                        phone="+44 7700 900123", current_location="London, United Kingdom",
                        authorized_countries="United Kingdom", years_experience=8,
                        notice_period="1 month")
DECLINE = "I prefer not to answer"
ELIGIBLE = ["I hold citizenship or permanent residency (No visa/sponsorship required)",
            "I hold a temporary work visa / permit that allows me to work full-time",
            "I hold a student or temporary visa with work-hour restrictions",
            "I do not currently have work authorization and will require visa sponsorship", "Other"]


def _q(label, type_="SELECT", required=True, options=(), multiple=False):
    return {"type": type_, "label": label, "required": required, "options": list(options),
            "multiple": multiple, "value": "", "id": "question_x", "ordinal": 0}


def test_text_question_from_the_profile():
    assert sr.plan_question(_q("What is your notice period?", "TEXT"), PROFILE) == {"value": "1 month"}


def test_self_describe_text_is_left_empty():
    assert sr.plan_question(_q("If you have chosen to self describe, please specify below", "TEXT",
                               required=False), PROFILE) is None


@pytest.mark.parametrize("label", [
    "What's your age?",
    "Are you part of the first generation of your family to study further education? e.g. college or university?",
    "Do you have, or have you previously had, a disability or neurodiversity?",
    "What gender do you most closely identify with?",
    "Do you identify with a gender that is different to the gender assigned to you at birth?",
    "Are you Hispanic/Latin American? (https://wise.jobs/definitions)",
    "If you're applying from the US, please let us know your veteran status.",
])
def test_diversity_questions_only_ever_decline(label):
    opts = ["18-24", "25-34", "Yes", "No", "Man", "Woman", DECLINE]
    assert sr.plan_question(_q(label, options=opts), PROFILE) == {"value": DECLINE}


def test_multi_select_diversity_declines_as_a_list():
    q = _q("I identify my sexual orientation as (mark all that apply)", options=["Bisexual", DECLINE],
           multiple=True)
    assert sr.plan_question(q, PROFILE) == {"value": [DECLINE]}


def test_diversity_without_a_decline_option_is_unanswered():
    assert sr.plan_question(_q("What gender do you most closely identify with?",
                               options=["Man", "Woman"]), PROFILE) is None


def test_eligibility_wording_is_not_guessed():
    """'Yes, authorized' does not say citizen vs visa holder: left to the user."""
    assert sr.plan_question(_q("How are you eligible to work in this location?", options=ELIGIBLE),
                            PROFILE) is None


def test_extra_answers_pick_the_matching_option():
    p = {**PROFILE, "extra_answers": [("eligible to work in this location",
                                        "I hold citizenship or permanent residency")]}
    assert sr.plan_question(_q("How are you eligible to work in this location?", options=ELIGIBLE),
                            p)["value"] == ELIGIBLE[0]


def test_personal_radio_facts_are_not_guessed():
    for label in ("Are you currently a Wise customer?",
                  "Does the advertised salary band meet your expectations?"):
        assert sr.plan_question(_q(label, "RADIO", options=["Yes", "No"]), PROFILE) is None


def test_info_and_languages_blocks_are_skipped():
    assert sr.plan_question(_q("", "INFO", required=False), PROFILE) is None
    assert sr.plan_question(_q("Languages", "LANGUAGES", required=False), PROFILE) is None


def test_city_suggestion_country_match():
    assert sr.t_has("London, England, United Kingdom", "united kingdom")
    assert not sr.t_has("London, Ontario, Canada", "united kingdom")
    assert sr.t_has("Taipei, Taipei City, Taiwan", "taiwan")


class _Boom:
    def evaluate_all(self, _js):
        raise RuntimeError("detached")


def test_option_labels_survives_a_detached_menu():
    # The label-reading itself (property, not attribute) runs in a real
    # browser: tests/e2e/test_smartrecruiters_apply_browser.py
    # ::test_option_labels_reads_the_label_property.
    assert sr.option_labels(_Boom()) == []


def test_city_country_match_is_whole_part_only():
    assert sr.t_has("San Francisco, CA, US", "CA")
    assert not sr.t_has("Kingston, Jamaica", "CA")                      # not a substring
    assert not sr.t_has("London, Ontario, Canada", "United Kingdom")


def test_apply_url_falls_back_to_the_job_page(monkeypatch):
    import httpx

    def down(*_a, **_k):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "get", down)
    job = {"token": "Wise", "job_id": "1", "url": "https://jobs.smartrecruiters.com/Wise/1"}
    assert sr.SmartRecruitersAdapter().apply_url(job) == "https://jobs.smartrecruiters.com/Wise/1?oga=true"


def test_human_check_wait_only_in_a_headed_run(monkeypatch):
    monkeypatch.setenv("ATS_HUMAN_CHECK_WAIT", "300")
    monkeypatch.setenv("ATS_HEADLESS", "1")
    assert sr.human_check_wait() == 0                                   # nobody can see the window
    monkeypatch.setenv("ATS_HEADLESS", "0")
    assert sr.human_check_wait() == 300
    monkeypatch.setenv("ATS_HUMAN_CHECK_WAIT", "99999")
    assert sr.human_check_wait() == 900                                 # capped
    monkeypatch.setenv("ATS_HUMAN_CHECK_WAIT", "soon")
    assert sr.human_check_wait() == 0


def test_textarea_question_is_answered_like_text():
    q = {"type": "TEXTAREA", "label": "What is your annual gross salary expectation?",
         "required": True, "options": [], "multiple": False}
    profile = {"extra_answers": [("annual gross salary", "90000 SGD per year")]}
    assert sr.plan_question(q, profile) == {"value": "90000 SGD per year"}


def test_unlisted_posting_maps_to_the_listed_one_by_reference_number():
    from src.jobapply.tools.ats_router import BoardRef
    from src.jobapply.tools.ats_smartrecruiters import SmartRecruitersAdapter

    class _R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"refNumber": "JR1", "name": "Backend Engineer"}

    class _C:
        def get(self, url, params=None):
            assert url.endswith("/DeliveryHero/postings/111")
            return _R()

    ref = BoardRef("smartrecruiters", "DeliveryHero", "111")
    job = lambda jid, num, title="Backend Engineer": {"job_id": jid, "ref_number": num, "title": title}  # noqa: E731
    find = lambda jobs: SmartRecruitersAdapter().listed_job_id(_C(), ref, jobs)  # noqa: E731
    assert find([job("222", "JR1"), job("333", "JR2")]) == "222"
    assert find([job("222", "JR1"), job("333", "JR1")]) == ""        # ambiguous: no guess
    assert find([job("222", "JR1", "Another job")]) == ""


@pytest.mark.parametrize("saved, typed", [
    ("9,393 GBP per year", "9393"),
    ("£9,393 a year", "9393"),
    ("12,000 USD per year", None),                    # another currency: never converted
    ("9393", None),                                   # no currency stated
    ("$12,000 per year", None),                       # whose dollars?
    ("800 GBP per month", None),                      # the question asks for a year
    ("9,393 GBP", None),                              # no period stated
    ("9,000 - 10,000 GBP per year", None),            # a range
    ("9,393 GBP (12,000 USD) per year", None),
    ("50k GBP per year", None),                       # would be typed as 50
])
def test_currency_box_takes_only_a_saved_amount_in_its_currency_and_period(saved, typed):
    # ASOS, live 2026-12-28: a required number box "Salary in GBP".
    q = {**_q("What is your current annual salary?", "CURRENCY"), "units": "GBP"}
    plan = sr.plan_question(q, {"extra_answers": [("current annual salary", saved)]})
    assert plan == ({"value": typed} if typed else None)


def test_currency_box_is_never_put_to_the_llm():
    q = {**_q("What is your current annual salary?", "CURRENCY"), "units": "GBP"}
    asked = []  # recorded, not raised: call_answer_fn swallows exceptions

    def llm(*a):
        asked.append(a)
        return "9,393 GBP per year"
    assert sr.plan_question(q, PROFILE, llm) is None
    assert asked == []


def test_currency_box_period_ignores_the_employers_note():
    label = "What is your current annual salary? Note: we pay salaries every month"
    q = {**_q(label, "CURRENCY"), "units": "GBP"}
    plan = sr.plan_question(q, {"extra_answers": [("current annual salary", "9,393 GBP per year")]})
    assert plan == {"value": "9393"}


LEVELS = ["Beginner", "Intermediate", "Advanced", "Fluent", "Native"]


@pytest.mark.parametrize("saved, rows", [
    ("level of english: C1 - Advanced", [("English", "Advanced")]),
    ("level of english: Advanced\nlevel of proficiency in chinese: Native or bilingual",
     [("English", "Advanced"), ("Chinese", "Native")]),
    ("level of english: intermediate to advanced", []),   # names two: not guessed
    ("level of english: C1", []),                          # names none of the options
    ("", []),
])
def test_language_rows_use_only_a_saved_level(saved, rows):
    p = {**build_profile(first_name="A", last_name="B", email="c@d.e", extra_answers=saved),
         "languages": "English, Chinese"}
    assert sr.plan_languages(p, LEVELS) == rows
