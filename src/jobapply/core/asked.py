"""What a form question asks, and the candidate's saved answer to it. Pure.

Employers append fine print to a question ("… NOTE: … permanent resident …",
"For purposes of this question … I-140 …"). A keyword or rule that hits a word in
there answers a question nobody asked, so everything that reads a label for its
meaning goes through ``asked_text``, and everything that looks up a saved
"keyword: answer" line goes through ``saved_answer`` / ``saved_answers``.
``tests/unit/test_asked.py`` fails on a private copy of that lookup.
"""
import re
from collections.abc import Iterable

_NOTE_RE = re.compile(r"\bnote\s*:|for (the )?purposes? of this question|\bplease note\b", re.I)


def asked_text(label: str) -> str:
    """The question in ``label``, without the note that follows it. A label that
    opens with its note, or asks only after it, is returned whole."""
    label = label or ""
    m = _NOTE_RE.search(label)
    if m is None:
        return label
    head, tail = label[:m.start()], label[m.end():]
    if not re.search(r"\w{2}", head) or ("?" in tail and "?" not in head):
        return label
    return head


def saved_answers(label: str, saved: Iterable[tuple[str, str]] | None) -> list[str]:
    """Every saved answer whose keyword is in the question ``label`` asks, in order."""
    asked = asked_text(label).lower()
    return [answer for keyword, answer in saved or () if keyword and keyword.lower() in asked]


def saved_answer(label: str, saved: Iterable[tuple[str, str]] | None) -> str | None:
    """The first of ``saved_answers``, or None."""
    return next(iter(saved_answers(label, saved)), None)
