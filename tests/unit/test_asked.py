"""A form question is answered by what it asks, never by its fine print.

One owner for both halves: ``core/asked.py``. The behaviour tests append the notes
employers really wrote to questions the rules answer and expect the same answer;
the last test fails on a private copy of the saved-answer lookup, which is how the
fix kept missing Seek, 104, Workday and the unanswered-questions report.
"""
import ast
from pathlib import Path

import pytest

from src.jobapply.core.asked import asked_text, saved_answer, saved_answers
from src.jobapply.core.planning import Question, answer_question
from src.jobapply.core.profile import build_profile, with_job_location
from src.jobapply.core.rules import rule_answer
from src.jobapply.tools import tw104_questions, unanswered, workday_fields
from src.jobapply.tools.seek_answers import seek_rule

ROOT = Path(__file__).resolve().parents[2]

NOTES = {
    "intel-residency": " NOTE: Individuals who are currently a lawful permanent resident should answer accordingly.",
    "intel-employer": " NOTE: Individuals currently on work visas specific to their current employer "
                      "(e.g., H-1B, O-1, TN) should answer “Yes”.",
    "broadcom-i140": " For purposes of this question “support or sponsorship” means an H-1B visa petition "
                     "(also known as I-140 portability).",
    "consent": " Please note that by applying you agree to our privacy policy.",
}
QUESTIONS = [
    "Do you now, or in the future, require Acme to sponsor you for a visa to work in the United States?",
    "Are you authorized to work in the United States?",
    "How did you hear about us?",
    "What is your notice period?",
    "What are your salary expectations?",
    "Which university did you attend?",
    "Have you ever been employed by Acme?",
    "Do you have 5 or more years of professional experience?",
    "Will you be able to join us on site?",
]


def _profile(**kw):
    p = build_profile(first_name="Ada", last_name="Lovelace", email="a@b.c", current_location="Taipei, Taiwan",
                      authorized_countries="Taiwan", notice_period="2 weeks", salary_expectation="70000",
                      current_company="Self-employed", school="NTU", **kw)
    return with_job_location(p, "United States", "acme")


@pytest.mark.parametrize("note", NOTES.values(), ids=NOTES)
@pytest.mark.parametrize("question", QUESTIONS)
def test_a_note_never_changes_the_answer(question, note):
    assert rule_answer(question + note, _profile()) == rule_answer(question, _profile())


@pytest.mark.parametrize("label, asked", [
    ("Do you need a visa? NOTE: see I-140", "Do you need a visa? "),
    ("Please note: we hire in Taiwan only. Are you a citizen?",) * 2,          # opens with its note
    ("We value privacy. Please note our policy. Do you agree?",) * 2,          # asks only after it
    ("Describe a notebook project",) * 2,
    ("", ""),
])
def test_asked_text(label, asked):
    assert asked_text(label) == asked


def test_saved_answers_ignore_the_note():
    saved = [("i-140", "No"), ("sponsorship", "Yes"), ("visa", "None")]
    q = "Do you need visa sponsorship? For purposes of this question, I-140 counts."
    assert saved_answers(q, saved) == ["Yes", "None"]
    assert saved_answer(q, saved) == "Yes"
    assert saved_answer("Was your I-140 approved?", saved) == "No"
    assert saved_answer("anything", None) is None


# ── each surface that once had its own copy of the lookup ────────────────────

LABEL = "Do you have relatives here? NOTE: do not list your bank account."
SAVED = [("bank account", "12345")]


def test_104_does_not_answer_from_the_note():
    q = {"index": 0, "label": LABEL, "required": True, "kind": "text", "options": []}
    assert tw104_questions.plan([q], SAVED) == ([], [LABEL])


def test_seek_does_not_answer_from_the_note():
    q = Question("q", "Which best describes your right to work in Australia? "
                      "Please note: a police check applies.", "select", True,
                 ["I'm a citizen", "I need sponsorship"])
    profile = {"authorized_countries": {"australia"}, "extra_answers": [("police check", "I'm a citizen")]}
    assert seek_rule(q, profile, "Australia") == "__skip__"


def test_workday_source_search_does_not_type_an_answer_from_the_note():
    terms = workday_fields.source_search_terms(
        "How did you hear about us? NOTE: do not list your bank account.", {"extra_answers": SAVED})
    assert "12345" not in terms


def test_relocate_option_is_not_picked_from_the_note():
    q = Question("q", "Are you located in or willing to relocate to the job's country? "
                      "Please note: do not list your bank account.", "select", True, ["Yes, there", "12345"])
    assert answer_question(q, {"extra_answers": SAVED}) is None


def test_the_unanswered_report_keeps_a_question_only_its_note_covers():
    run = {"skipped": [{"job_id": "1", "unanswered": [LABEL]}]}
    (row,) = unanswered.rank([run], SAVED)
    assert row["question"] == LABEL
    # …and the keyword it proposes is one the lookup can match again.
    assert saved_answer(LABEL, [(row["keyword"], "No")]) == "No"


# ── no private copies ────────────────────────────────────────────────────────

def _private_lookups(source: str) -> list[int]:
    """Lines of a loop over saved answers that test the keyword against a text:
    ``kw.lower() in text``, or ``kw in text`` for a variable named like a keyword."""
    hits = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.For):
            targets = [node.target]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            targets = [g.target for g in node.generators]
        else:
            continue
        pair_heads = {t.elts[0].id for t in targets
                      if isinstance(t, ast.Tuple) and len(t.elts) == 2 and isinstance(t.elts[0], ast.Name)}
        kw_names = {n.id for t in targets for n in ast.walk(t)
                    if isinstance(n, ast.Name) and n.id in ("kw", "keyword")}
        for cmp in ast.walk(node):
            if not (isinstance(cmp, ast.Compare) and isinstance(cmp.ops[0], ast.In)):
                continue
            left = ast.unparse(cmp.left)
            if left in kw_names or left in {f"{n}.{f}()" for n in pair_heads for f in ("lower", "casefold")}:
                hits.add(cmp.lineno)
    return sorted(hits)


def test_saved_answers_are_looked_up_only_in_core_asked():
    found = [f"{path.relative_to(ROOT)}:{line}"
             for path in sorted((ROOT / "src" / "jobapply").rglob("*.py")) if path.name != "asked.py"
             for line in _private_lookups(path.read_text(encoding="utf-8"))]
    assert not found, ("match a saved answer's keyword with src.jobapply.core.asked.saved_answer(label, "
                       "saved): a private `kw in label` also matches the question's fine print:\n"
                       + "\n".join(found))
