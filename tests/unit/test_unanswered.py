from src.automation.tools import unanswered as un

GITLAB = "Have you previously worked at GitLab?"


def _skip(job_id, *questions, company="Acme"):
    return {"platform": "greenhouse", "token": company, "job_id": job_id, "company": company,
            "status": "skipped", "unanswered": list(questions)}


def test_rank_counts_each_job_once_and_puts_unlocking_questions_first():
    runs = [
        {"skipped": [_skip(1, "Old question we now answer", GITLAB), _skip(2, GITLAB, "What is your degree subject?")]},
        {"steps": [{"result": {"skipped": [_skip(1, GITLAB), _skip(3, "What is your degree subject?")]}}]},
        {"applied": [{"platform": "greenhouse", "token": "Acme", "job_id": 3, "status": "submitted"}]},
    ]
    rows = un.rank(runs)
    assert [(r["question"], r["jobs"], r["unlocks"]) for r in rows] == [
        (GITLAB, 2, 1), ("What is your degree subject?", 1, 0)]
    # A question already saved is gone, and the job it shared now misses only one.
    left = un.rank(runs, [("previously worked at gitlab", "No")])
    assert [(r["question"], r["unlocks"]) for r in left] == [("What is your degree subject?", 1)]


def test_short_labels_are_never_offered_as_keywords():
    assert un.keyword_for("Degree") == "" and un.keyword_for("Legal Address?") == ""
    assert un.keyword_for("If YES: name the person who referred you\nplease") == "name the person who referred you"


def test_filled_form_round_trips_without_replacing_saved_answers():
    form = un.template(un.rank([{"skipped": [_skip(1, GITLAB), _skip(2, "Degree")]}]))
    assert "Degree" not in form
    assert un.new_answers(form, "") == []                                        # nothing filled in
    filled = form.replace(f"{GITLAB}: ", f"{GITLAB}: No")
    assert un.new_answers(filled, "") == [(GITLAB, "No")]
    assert un.new_answers(filled, f"{GITLAB.lower()}: Yes\n") == []
