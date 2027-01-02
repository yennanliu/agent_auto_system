"""LinkedIn Easy Apply questions: answered from what we know, never guessed."""
import time

import pytest

from src.jobapply.tools import linkedin_answers as a
from tests.unit.test_linkedin_apply import _fake_run, _job


def _profile(location="Japan", **kw):
    kw = {"nationality": "Taiwanese", "years_experience": 8, "languages": "English, Chinese",
          "phone": "0900", "current_location": "Taipei, Taiwan", **kw}
    return a.candidate_profile(job_location=location, **kw)


def _f(label, kind="text", options=(), **kw):
    return {"key": "q0", "label": label, "kind": kind, "options": list(options), "value": "",
            "required": True, "numeric": False, "error": "", "invalid": False, **kw}


def _value(field, profile=None):
    answers, unanswered = a.plan_form([field], profile or _profile())
    assert len(answers) + len(unanswered) <= 1
    return answers[0]["value"] if answers else None


YN = ("Yes", "No")
LEVELS = ("None", "Conversational", "Professional", "Native or bilingual")


@pytest.mark.parametrize("field, want", [
    (_f("Will you now or in the future require sponsorship for a work visa?", "select", YN), "Yes"),
    (_f("Are you legally authorized to work in Japan?", "select", YN), "No"),
    (_f("Do you have Japanese language proficiency of N2 or above?", "select", YN), "No"),
    (_f("What is your level of proficiency in Japanese?", "select", LEVELS), "None"),
    (_f("How many years have you been speaking Japanese?", numeric=True), "0"),
    (_f("日本語レベル", "select", ("なし", "N3", "N2", "N1")), "なし"),
    (_f("How many years of work experience do you have?", numeric=True), "8"),
    (_f("Nationality", "select", ("Japan", "Taiwan")), "Taiwan"),
    (_f("Mobile phone number"), "0900"),
    (_f("I agree to the privacy policy", "agree"), True),
    # Nothing we know answers these, and the old filler said Yes / 8 / the first option.
    (_f("How many years of experience do you have with COBOL?", numeric=True), None),
    (_f("Have you managed a team of 50?", "select", YN), None),
    (_f("Which team interests you?", "select", ("Alpha", "Beta")), None),
])
def test_answers_are_true_or_left_open(field, want):
    assert _value(field) == want


def test_rights_at_home_ignore_the_saved_answer_for_abroad():
    ask = _f("Do you require visa sponsorship?", "select", YN)
    saved = [("require visa sponsorship", "Yes")]
    assert _value(ask, {**_profile("Taiwan"), "extra_answers": saved}) == "No"
    assert _value(ask, {**_profile("Japan"), "extra_answers": saved}) == "Yes"


def test_without_languages_or_nationality_those_questions_stay_open():
    assert _value(_f("What is your level of proficiency in Japanese?", "select", LEVELS),
                  _profile(languages="")) is None
    assert _value(_f("Are you authorized to work in Japan?", "select", YN),
                  _profile(nationality="", current_location="")) is None


def test_money_is_only_given_in_the_currency_asked_for():
    euros = [("expected salary", "50,000€")]
    p = {**_profile(), "extra_answers": euros}
    assert _value(_f("Expected salary (JPY)", numeric=True), p) is None
    assert _value(_f("Expected salary"), p) is None  # a job in Japan
    assert _value(_f("Expected salary in EUR", numeric=True), p) == "50000"
    p = {**_profile(), "extra_answers": [*euros, ("expected annual salary in jpy", "10,000,000 JPY per year")]}
    assert _value(_f("Expected salary", numeric=True), p) == "10000000"
    assert _value(_f("What is your desired annual compensation?"), p) == "10,000,000 JPY per year"
    assert _value(_f("希望年収（万円）", numeric=True), p) == "1000"
    assert _value(_f("Expected monthly salary (JPY)", numeric=True), p) is None
    bands = ("Under ¥8,000,000", "¥8,000,000 - ¥12,000,000", "Over ¥12,000,000")
    assert _value(_f("Expected salary", "select", bands), p) == bands[1]
    assert _value(_f("Current annual salary", numeric=True), p) is None


def test_what_linkedin_filled_in_stays_but_not_a_language_claim():
    assert a.plan_form([_f("City", value="Taipei")], _profile()) == ([], [])
    assert a.plan_form([_f("Pick one", "select", ("A", "B"), value="A")], _profile()) == ([], [])
    claimed = _f("What is your level of proficiency in Japanese?", "select", LEVELS, value="Professional")
    assert _value(claimed) == "None"
    _, left = a.plan_form([claimed], _profile(languages=""))
    assert [f["label"] for f in left] == [claimed["label"]]


def test_optional_questions_without_an_answer_do_not_block():
    assert a.plan_form([_f("Anything else?", required=False)], _profile()) == ([], [])


def test_a_blocked_form_is_reopened_once_its_question_has_an_answer():
    ask = _f("How many years of experience do you have with COBOL?", numeric=True)
    a.remember_blocked("1", "required question", [ask])
    assert a.still_blocked("1", _profile())["unanswered"] == [ask["label"]]
    answered = {**_profile(), "extra_answers": [("experience do you have with cobol", "2 years")]}
    assert a.still_blocked("1", answered) is None
    assert a.still_blocked("2", _profile()) is None


def test_a_stuck_form_is_left_alone_for_a_while(monkeypatch):
    a.remember_blocked("1", "did not move on", [_f("City")], stuck=True)
    assert a.still_blocked("1", _profile())
    later = time.time() + a.STUCK_TTL_SECS + 1
    monkeypatch.setattr(a.time, "time", lambda: later)
    assert a.still_blocked("1", _profile()) is None


def test_run_does_not_open_or_judge_a_blocked_job(monkeypatch, tmp_path):
    a.remember_blocked("1", "required question(s)", [_f("Years of experience with COBOL?")])
    judged = []
    r, opened, logs = _fake_run(monkeypatch, tmp_path, [_job("1"), _job("2")], {},
                                relevance_fn=lambda title, meta: (judged.append(title), (True, ""))[1])
    assert opened == ["2"] and len(judged) == 1
    assert r["skipped"][0]["unanswered"] == ["Years of experience with COBOL?"]
    assert "not opened again" in r["skipped"][0]["reason"]
